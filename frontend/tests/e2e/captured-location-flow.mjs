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
      if(request.postData && url.pathname.endsWith("/actions")) requests.push(JSON.parse(request.postData));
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
  await until(()=>has("Review locations"),"mobile review button");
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
    tool("search_location",{role:"dropoff",query:"Olive Garden",kind:"restaurant",stated_locality:"Phoenix, Arizona, USA"}),
    tool("request_human_input",{question:"Which Phoenix Olive Garden branch?",purpose:"candidate_selection",role:"dropoff"}),
  ]);
  await chat("Olive Garden in Phoenix, Arizona, USA");
  await until(()=>has("2501 West Happy Valley Road"),"captured Phoenix cards");
  assert.equal(await ev("document.querySelectorAll('.location-choice').length"),5);
  await click("Show on map");
  await until(()=>ev("!!document.querySelector('.location-map-pin--focused')"),"captured marker highlight");
  await click("Close map");
  await script([
    tool("select_location_candidate",{role:"dropoff",option_number:2}),
    {text:"Your Cactus Road drop-off is saved."},
  ]);
  await chat("the second one");
  await until(()=>has("Your Cactus Road drop-off is saved."),"numbered selection");
  await script([
    tool("search_location",{role:"pickup",query:"699 S Mill Ave, Tempe, AZ, USA"}),
    tool("request_human_input",{question:"Which pickup at this address?",purpose:"candidate_selection",role:"pickup"}),
  ]);
  await chat("Pick me up at 699 S Mill Ave, Tempe, AZ, USA");
  await until(()=>has("Taco Boy"),"captured address cards");
  assert.equal(await ev("document.querySelectorAll('.location-choice').length"),3);
  await script([{text:"Pickup at Taco Boy’s saved.",pause:true}]);
  const count = requests.length;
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
  await click("Choose");
  await until(()=>requests.length>count,"candidate selection sent");
  await until(async()=> (await (await fetch(api+"/test/pause")).json()).started,"model paused");
  await ev("window.interruptLocationReply()");
  await fetch(api+"/test/release",{method:"POST"});
  await until(()=>has("Are both locations correct?"),"saved confirmation question after interruption");
  assert.equal(await ev("document.body.innerText.split('Are both locations correct?').length-1"),1);
  await click("Review locations");
  await script([tool("create_quote_session"),tool("fetch_quotes"),{text:"Captured-location ride options ready."}]);
  await click("Confirm pickup and drop-off");
  await until(()=>has("Captured-location ride options ready."),"quote workflow");
  await until(()=>has("$18.25"),"ride provider results");
  const sessionId = chatSessions[0];
  assert.ok(sessionId);
  assert.ok(chatSessions.every(id => id === sessionId));
  const before = await ev(`(async()=>{
    const id=${JSON.stringify(sessionId)};
    return (await fetch(${JSON.stringify(api)}+'/api/trip-locations/'+id+'?user_id=demo_user')).json();
  })()`);
  assert.equal(before.pickup.lat,33.4233767);
  assert.equal(before.pickup.lng,-111.9397847);
  assert.equal(before.dropoff.lat,33.5980522);
  assert.equal(before.dropoff.lng,-111.9764103);
  const selected = requests.find(r=>r.action.type==="select_candidate");
  await click("Move pickup pin");
  await click("Use map center");
  await until(()=>has("Confirm pickup and drop-off"),"pin edit clears confirmation");
  assert.equal(await has("$18.25"),false);
  const stale = await ev(`(async()=>{
    const id=${JSON.stringify(sessionId)};
    return (await fetch(${JSON.stringify(api)}+'/api/trip-locations/'+id+'/actions',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({
        ...${JSON.stringify(selected)},action_id:crypto.randomUUID()
      })})).status;
  })()`);
  assert.equal(stale,409);
  await pause();
  ws.close();
  console.log("PASS saved-response UI: 5 Phoenix branches, 3 Tempe address candidates, numbered/card choice, pins, confirmation, exact quote coordinates, interrupted reply and stale action");
} finally {
  chrome.kill();
  await wait(500);
  await rm(tmp,{recursive:true,force:true});
}
