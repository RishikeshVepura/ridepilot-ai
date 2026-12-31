import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
const wait = ms => new Promise(r => setTimeout(r, ms));
const headed = process.env.L8_HEADED === "1";
const slowMs = Number(process.env.L8_SLOW_MS ?? 0);
assert.ok(Number.isInteger(slowMs) && slowMs >= 0, "L8_SLOW_MS must be a nonnegative integer");
const pause = () => wait(slowMs);
async function until(fn, label) {
  for (let i=0;i<160;i++) {
    try { const value = await fn(); if (value) return value; } catch {}
    await wait(150);
  }
  throw Error("Timed out: " + label);
}
const tmp = await mkdtemp("/private/tmp/ridepilot-l7-browser-");
const origin = process.env.L8_FRONTEND_URL;
const chrome = spawn("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  [...(headed ? ["--new-window", "--window-size=520,1000"] : ["--headless"]), "--remote-debugging-port=0", "--disable-background-networking", "--disable-sync",
   "--no-first-run", "--no-default-browser-check", "--disable-component-update", "--no-proxy-server",
   "--disable-features=Translate", "--user-data-dir="+tmp, "about:blank"], {stdio:"ignore"});
try {
  const port = (await until(() => readFile(tmp+"/DevToolsActivePort","utf8"),"Chrome startup")).split("\n")[0];
  await until(async () => (await fetch(origin)).ok, "Next startup");
  const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const ws = new WebSocket(tabs.find(x=>x.type==="page").webSocketDebuggerUrl);
  await new Promise((resolve,reject) => { ws.onopen=resolve; ws.onerror=reject; });
  const pending = new Map(); let n = 0;
  const send=(method,params={})=>new Promise((resolve,reject)=>{
    pending.set(++n,{resolve,reject}); ws.send(JSON.stringify({id:n,method,params}));
  });
  const api = process.env.L8_AI_URL;
  const requests = [];
  const chatSessions = [];
  let holdDropoffMove = false;
  let heldDropoffRequest;
  ws.onmessage = async evt => {
    const msg=JSON.parse(evt.data);
    if (msg.id) {
      const job=pending.get(msg.id); pending.delete(msg.id);
      if(msg.error && !msg.error.message.includes("Invalid InterceptionId")) job?.reject(Error(msg.error.message));
      else job?.resolve(msg.result);
    }
    if(msg.method!=="Fetch.requestPaused")return;
    const {requestId,request}=msg.params;
    const url=new URL(request.url);
    if(url.origin===origin || url.origin===api) {
      if (request.postData && url.pathname.endsWith("/actions")) {
        const body = JSON.parse(request.postData);
        requests.push(body);
        if (holdDropoffMove && body.action.type === "move_pin" && body.action.role === "dropoff") {
          heldDropoffRequest = requestId;
          return;
        }
      }
      if (url.origin === api && request.postData && url.pathname === "/api/chat/message") {
        chatSessions.push(JSON.parse(request.postData).chat_session_id);
      }
      return send("Fetch.continueRequest",{requestId});
    }
    await send("Fetch.failRequest",{requestId,errorReason:"BlockedByClient"});
  };
  await send("Runtime.enable");
  await send("Page.enable");
  if (headed) await send("Page.bringToFront");
  await send("Fetch.enable",{patterns:[{urlPattern:"*"}]});
  await send("Emulation.setDeviceMetricsOverride",{width:390,height:844,deviceScaleFactor:1,mobile:true});
  await send("Page.addScriptToEvaluateOnNewDocument",{source:`
    window.__gpsDenied = true;
    Object.defineProperty(navigator, "geolocation", {configurable: true, value: {
      getCurrentPosition(success, failure) {
        if (window.__gpsDenied) failure({code: 1});
        else success({coords:{latitude:33.4,longitude:-111.9,accuracy:12},timestamp:Date.now()});
      }
    }});
  `});
  await send("Page.navigate",{url:origin});
  const ev=async expression => {
    const result=await send("Runtime.evaluate",{expression,returnByValue:true,awaitPromise:true});
    if(result.exceptionDetails)throw Error(result.exceptionDetails.text);
    return result.result.value;
  };
  const click = async label => {
    await pause();
    return until(()=>ev(`(() => {const btn=Array.from(document.querySelectorAll('button')).find(x=>x.textContent.trim()===${JSON.stringify(label)}&&x.getBoundingClientRect().width&&!x.disabled&&Object.keys(x).some(k=>k.startsWith('__reactProps'))); if(!btn)return false;btn.click();return true})()`), "button "+label);
  };
  const has=phrase=>ev(`document.body.innerText.includes(${JSON.stringify(phrase)})`);
  const confirmationQuestions = () => ev("document.body.innerText.split('Are both locations correct?').length - 1");
  const hasTripLine = () => ev("!!document.querySelector('.trip-location-map .trip-location-map__line')");
  const selectedPinsFit = () => ev(`(() => {
    const map = document.querySelector('.trip-location-map').getBoundingClientRect();
    const markers = [...document.querySelectorAll('.location-map-pin--selected')];
    return markers.length === 2 && markers.every(marker => {
      const bounds = marker.getBoundingClientRect();
      return bounds.width > 0 && bounds.left >= map.left && bounds.right <= map.right
        && bounds.top >= map.top && bounds.bottom <= map.bottom;
    });
  })()`);
  await until(()=>has("Review locations"),"mobile review button");
  await click("Review locations");
  await until(()=>has("Use current location"),"mobile review panel");
  await ev(`(() => {
    window.__gpsDenied = true;
    Object.defineProperty(navigator, "geolocation", {configurable: true, value: {
      getCurrentPosition(success, failure) {
        if (window.__gpsDenied) failure({code: 1});
        else success({coords: {latitude:33.4,longitude:-111.9,accuracy:12},timestamp:Date.now()});
      }
    }});
  })()`);
  await click("Use current location");
  try { await until(()=>has("Location access was denied"),"GPS denial"); }
  catch (error) { console.log(await ev("JSON.stringify({text:document.body.innerText,gps:window.__gpsDenied,fn:navigator.geolocation.getCurrentPosition.toString(),buttons:Array.from(document.querySelectorAll('button')).map(x=>[x.textContent,x.disabled,x.getBoundingClientRect().width])})"));throw error; }
  await until(()=>requests.some(r=>r.action.type==="gps_failed"),"saved GPS failure");
  await ev("window.__gpsDenied = false");
  await until(()=>ev("!!Array.from(document.querySelectorAll('button')).find(b=>b.textContent.trim()==='Use current location'&&!b.disabled)"),"GPS retry enabled");
  await click("Use current location");
  await until(()=>has("GPS accuracy ±12 m"),"saved GPS accuracy");

  await click("Close map");
  const script = async steps => {
    const response = await fetch(api+"/test/script", {method:"POST",
      headers:{"Content-Type":"application/json"},body:JSON.stringify(steps)});
    assert.equal(response.status,200);
  };
  const tool = (name,args={}) => ({tool:name,args});
  const chat = async text => {
    await pause();
    await until(() => ev("!!document.querySelector('textarea') && Object.keys(document.querySelector('textarea')).some(key => key.startsWith('__reactProps'))"), "chat hydrated");
    await ev(`(() => {const input=document.querySelector('textarea');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(input,${JSON.stringify(text)});input.dispatchEvent(new Event('input',{bubbles:true}));})()`);
    await until(()=>ev("!!document.querySelector('button[type=submit]:not([disabled])')"),"chat send enabled");
    await ev("document.querySelector('button[type=submit]').click()");
  };
  await script([
    tool("search_location",{role:"dropoff",query:"Olive Garden",kind:"restaurant"}),
    tool("request_human_input",{question:"Which drop-off branch?",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("Olive Garden");
  await until(()=>has("Olive Garden Tempe branch 2"),"real nearby results");
  await script([tool("select_location_candidate",{role:"dropoff",option_number:2}),{text:"Second branch selected."}]);
  await chat("the second one");
  await until(()=>has("Are both locations correct?"),"saved confirmation question after numbered selection");
  assert.equal(await has("Second branch selected."), false);
  await click("Review locations");
  await until(()=>has("Olive Garden Tempe branch 2"),"selected drop-off");
  assert.equal(await hasTripLine(), false);
  await until(selectedPinsFit, "both selected pins fit when the mobile map opens");
  await click("Close map");
  assert.equal(await has("$18.25"), false);
  await script([tool("confirm_pickup_dropoff"),tool("create_quote_session"),tool("fetch_quotes"),{text:"Your ride options are ready."}]);
  await chat("yes");
  await until(()=>has("Your ride options are ready."),"quote turn");
  await until(()=>has("$18.25"),"real Quote Service offers");
  await click("View trip map");
  await until(hasTripLine, "confirmed line on the editable map");
  assert.equal(await ev("document.querySelectorAll('.leaflet-container').length"), 1);
  await send("Emulation.setDeviceMetricsOverride", {width:1280,height:900,deviceScaleFactor:1,mobile:false});
  await until(() => ev("window.innerWidth === 1280 && !!document.querySelector('.trip-location-map__line')"),
    "confirmed line on desktop");
  assert.equal(await ev("document.querySelectorAll('.leaflet-container').length"), 1);
  const sessionId = chatSessions[0];
  assert.ok(sessionId);
  const tripUrl = api + "/api/trip-locations/" + sessionId;
  const getDraft = async () => (await fetch(tripUrl + "?user_id=demo_user")).json();
  const act = async action => ev(`(async()=>{
    const url=${JSON.stringify(tripUrl)};
    const draft=await (await fetch(url+'?user_id=demo_user')).json();
    const response=await fetch(url+'/actions',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:'demo_user',
        action_id:crypto.randomUUID(),expected_version:draft.version,
        action:${JSON.stringify(action)}})});
    return {status:response.status,body:await response.json()};
  })()`);
  const beforeReplacement = await getDraft();
  await ev(`(() => {
    const original = window.fetch;
    window.delayedOldDraft = false;
    window.fetch = (url, options) => {
      if (String(url).startsWith(${JSON.stringify(tripUrl + "?")})) {
        window.fetch = original;
        window.delayedOldDraft = true;
        return new Promise(resolve => {
          window.releaseOldDraft = () => resolve(new Response(
            ${JSON.stringify(JSON.stringify(beforeReplacement))},
            {headers: {"Content-Type": "application/json"}}
          ));
        });
      }
      return original(url, options);
    };
  })()`);
  await script([
    tool("search_location", {role:"dropoff", query:"33.46, -111.92"}),
    tool("request_human_input", {question:"Which replacement?",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("Show 33.46, -111.92 as an alternative drop-off");
  await until(() => has("Replacement drop-off choices"), "one replacement card in chat");
  await until(() => ev("document.querySelectorAll('.location-map-pin--replacement').length === 1"),
    "one replacement pin alongside the active route");
  await until(() => ev("window.delayedOldDraft"), "older same-version refresh delayed");
  await ev(`new Promise(resolve => {
    window.releaseOldDraft();
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  })`);
  assert.equal(await ev("document.querySelectorAll('.location-map-pin--selected').length"), 2);
  assert.equal(await ev("document.querySelectorAll('.location-map-pin--replacement').length"), 1);
  assert.equal(await ev("document.querySelectorAll('.location-choices__list li').length"), 1);
  await click("Show on map");
  await until(() => ev("!!document.querySelector('.location-map-pin--replacement.location-map-pin--focused')"),
    "preview focuses the replacement pin");
  const preview = await getDraft();
  assert.equal(preview.version, beforeReplacement.version);
  assert.equal(preview.confirmed_version, beforeReplacement.confirmed_version);
  assert.equal(preview.dropoff.lat, beforeReplacement.dropoff.lat);
  assert.equal(await hasTripLine(), true);
  assert.equal(await has("$18.25"), true);
  const beforeReplacementQuestion = await confirmationQuestions();
  await script([tool("confirm_pickup_dropoff")]);
  await click("Choose as drop-off");
  await until(async () => await confirmationQuestions() === beforeReplacementQuestion + 1,
    "card choice saves a question despite an early model confirmation call");
  await until(async () => !await hasTripLine() && !await has("$18.25"), "old confirmation and quotes cleared");
  const replacement = await getDraft();
  assert.equal(replacement.dropoff.lat, 33.46);
  assert.equal(replacement.replacement_options, null);
  assert.equal(replacement.confirmed_version, null);
  assert.equal(replacement.pending_confirmation_version, replacement.version);
  assert.ok(requests.some(r => r.action.type === "select_replacement_candidate"));
  assert.equal((await act({
    type:"place_pin", role:"dropoff", lat:beforeReplacement.dropoff.lat, lng:beforeReplacement.dropoff.lng,
  })).status, 200);
  await script([tool("confirm_pickup_dropoff"),{text:"Review the updated locations first."}]);
  await chat("yes");
  await until(() => has("Review the updated locations first."), "a yes after a pin edit is rejected");
  assert.equal((await getDraft()).confirmed_version, null);
  assert.equal(await has("$18.25"), false);
  await script([tool("create_quote_session"),tool("fetch_quotes"),{text:"Original route quotes are ready."}]);
  await click("Confirm pickup and drop-off");
  await until(() => has("Original route quotes are ready."), "restored route quotes");
  await send("Emulation.setDeviceMetricsOverride", {width:390,height:844,deviceScaleFactor:1,mobile:true});
  await click("Close map");
  await until(()=>has("View trip map"),"confirmed map remains reachable on mobile");
  await click("View trip map");
  await click("Fit all pins");
  await until(selectedPinsFit, "both confirmed pins are in view");
  const dropoffMarker = await ev(`(() => {
    const b = document.querySelector('.location-map-pin--dropoff').getBoundingClientRect();
    return {x:b.x+15,y:b.y+12};
  })()`);
  holdDropoffMove = true;
  await send("Input.dispatchMouseEvent", {type:"mousePressed", ...dropoffMarker, button:"left", buttons:1, clickCount:1});
  const dragTarget = {x:dropoffMarker.x-24, y:dropoffMarker.y+14};
  await send("Input.dispatchMouseEvent", {type:"mouseMoved", ...dragTarget, button:"left", buttons:1});
  await until(() => ev("getComputedStyle(document.querySelector('.trip-location-map__line')).visibility === 'hidden'"),
    "line hides while dragging drop-off");
  await send("Input.dispatchMouseEvent", {type:"mouseReleased", ...dragTarget, button:"left", clickCount:1});
  await until(() => heldDropoffRequest, "drop-off move waits for save");
  await until(async () => !await hasTripLine(), "line stays hidden while drop-off move is pending");
  holdDropoffMove = false;
  await send("Fetch.continueRequest", {requestId:heldDropoffRequest});
  await until(()=>has("Confirm pickup and drop-off"),"moving drop-off clears confirmation");
  assert.equal(await hasTripLine(), false);
  await click("Close map");
  await script([
    tool("search_location",{role:"dropoff",query:"Olive Garden",kind:"restaurant",stated_locality:"Phoenix"}),
    tool("request_human_input",{question:"Which Phoenix branch?",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("Olive Garden in Phoenix");
  await until(()=>has("Olive Garden Phoenix branch 1"),"cross-city candidates");
  const beforePhoenixQuestion = await confirmationQuestions();
  await script([{text:"Phoenix branch saved.",pause:true}]);
  const countBeforeSelection = requests.length;
  await ev(`(() => {
    const fetchOriginal = window.fetch;
    const controller = new AbortController();
    window.interruptLocationReply = () => controller.abort();
    window.fetch = (url, options) => {
      if (options?.method === "POST" && String(url).endsWith("/actions")) {
        window.fetch = fetchOriginal;
        return fetchOriginal(url, {...options, signal: controller.signal});
      }
      return fetchOriginal(url, options);
    };
  })()`);
  await click("Choose as drop-off");
  await until(()=>requests.length > countBeforeSelection,"selection request sent");
  await until(async () => (await (await fetch(api+"/test/pause")).json()).started,"action model paused");
  await ev("window.interruptLocationReply()");
  await fetch(api+"/test/release",{method:"POST"});
  await until(async () => await confirmationQuestions() === beforePhoenixQuestion + 1,
    "saved confirmation question after interruption");

  await script([
    tool("search_location",{role:"dropoff",query:"123 Main St, Phoenix"}),
    tool("request_human_input",{question:"Choose the street address.",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("123 Main St, Phoenix");
  await until(()=>has("123 Main St, Phoenix, Arizona"),"street address");
  const beforeAddressQuestion = await confirmationQuestions();
  await script([{text:"Address saved."}]);
  await click("Choose as drop-off");
  await until(async () => await confirmationQuestions() === beforeAddressQuestion + 1,
    "address choice");
  assert.equal((await act({type:"change_point",role:"dropoff"})).status, 200);
  await script([
    tool("search_location",{role:"dropoff",query:"Olive Garden",kind:"restaurant"}),
    tool("request_human_input",{question:"Choose a nearby branch again.",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("Find Olive Garden nearby again");
  await until(()=>has("Choose a nearby branch again."),"new nearby search");
  // Drive authenticated browser HTTP for the correction race while the same
  // session SSE updates the actual location panel.
  assert.ok(chatSessions.every(id => id === sessionId));
  const move = async lat => ev(`(async()=>{
    const base=${JSON.stringify(api)};
    const id=${JSON.stringify(sessionId)};
    const draft=await (await fetch(base+'/api/trip-locations/'+id+'?user_id=demo_user')).json();
    const response=await fetch(base+'/api/trip-locations/'+id+'/actions',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:'demo_user',
        action_id:crypto.randomUUID(),expected_version:draft.version,
        action:{type:'move_pin',role:'pickup',lat:${lat},lng:-111.9}})});
    return {status:response.status,body:await response.json()};
  })()`);
  const small = await move(33.402);
  assert.equal(small.body.trip_locations.dropoff.status,"AWAITING_SELECTION");
  await script([
    tool("search_location",{role:"dropoff",query:"Olive Garden",kind:"restaurant"}),
    tool("request_human_input",{question:"Pickup moved. Choose from the refreshed results.",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  const large = await move(33.406);
  assert.equal(large.body.trip_locations.dropoff.status,"NEEDS_REFRESH");
  await until(()=>has("Pickup moved. Choose from the refreshed results."),"steered nearby search");
  const beforeRefreshedQuestion = await confirmationQuestions();
  await script([{text:"Refreshed branch saved."}]);
  await click("Choose");
  await until(async () => await confirmationQuestions() === beforeRefreshedQuestion + 1,
    "refreshed selection");
  await click("Review locations");
  assert.equal(await hasTripLine(), false);
  await fetch(process.env.L8_QUOTE_URL+"/test/delay-create",{method:"POST"});
  await script([tool("create_quote_session"),{text:"The points changed. Please review them."}]);
  await click("Confirm pickup and drop-off");
  await until(async () => (await (await fetch(process.env.L8_QUOTE_URL+"/test/held")).json()).held,"quote response held after commit");
  await until(hasTripLine, "reconfirmation redraws the line before quotes arrive");
  await move(33.407);
  await until(async () => !await hasTripLine(), "moving pickup clears the line");
  await fetch(process.env.L8_QUOTE_URL+"/test/release",{method:"POST"});
  await until(()=>has("Pickup or drop-off changed while I was replying."),"stale quote response handled");
  const state = await ev(`(async()=>{
    const id=${JSON.stringify(sessionId)};
    return (await fetch(${JSON.stringify(api)}+'/api/trip-locations/'+id+'?user_id=demo_user')).json();
  })()`);
  assert.equal(state.confirmed_version,null);
  assert.equal(await hasTripLine(), false);
  assert.equal(await has("$18.25"),false);

  await script([
    tool("search_location", {role:"dropoff", query:"33.6, -112.1"}),
    tool("request_human_input",{question:"Which replacement?",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("Change drop-off to 33.6, -112.1");
  await until(()=>has("Pin at 33.600000, -112.100000"), "replacement coordinates are shown");
  const beforeFartherQuestion = await confirmationQuestions();
  await script([{text:"Farther drop-off saved."}]);
  await click("Choose as drop-off");
  await until(async () => await confirmationQuestions() === beforeFartherQuestion + 1,
    "farther replacement selection");
  await until(selectedPinsFit, "replacing a selected endpoint refits the map");
  assert.equal(await hasTripLine(), false);

  const legacyKey = JSON.stringify("ridepilot_chat_session_id:demo_user");
  assert.equal(await ev(`localStorage.getItem(${legacyKey})`), null);
  await ev(`localStorage.setItem(${legacyKey}, ${JSON.stringify(sessionId)})`);
  await ev("window.previousChatPage = true");
  await send("Page.reload", {ignoreCache:true});
  await until(() => ev("!window.previousChatPage && !!document.querySelector('textarea')"), "reloaded browser");
  await script([{text:"This is a fresh chat."}]);
  await chat("Start a new chat");
  await until(() => has("This is a fresh chat."), "fresh chat reply");
  assert.ok(chatSessions.at(-1));
  assert.notEqual(chatSessions.at(-1), sessionId);
  assert.equal(await confirmationQuestions(), 0);
  assert.equal(await ev(`localStorage.getItem(${legacyKey})`), sessionId);
  await pause();
  ws.close();


  console.log("PASS browser → real AI tools → real Quote Service → PostgreSQL; locations, quote offers, interrupted reply, and fresh chat on reload");

} finally {
  chrome.kill();
  await wait(500);
  await rm(tmp,{recursive:true,force:true});
}
