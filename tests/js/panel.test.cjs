'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function panelFixture() {
  let Panel, listener;
  const frame = {style:{}, contentWindow:{postMessage(){}}, remove(){}};
  const events = [];
  const origin = 'https://homeassistant.example';
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,
    '../../custom_components/eos_energiezentrale/panel/web/panel.js'), 'utf8'), {
    HTMLElement: class {style = {}; append(){} dispatchEvent(event){events.push(event);}},
    CustomEvent,
    customElements: {get(){}, define(_name, value){Panel = value;}},
    location:{origin}, document:{createElement(){return frame;}},
    window:{addEventListener(_name, value){listener = value;}, removeEventListener(){}}
  });
  const panel = new Panel();
  const calls = [];
  panel.hass = {locale:{language:'de'}, callWS:async message => {calls.push(message); return {ok:true};}};
  panel.connectedCallback();
  return {panel, frame, calls, events, origin, send:message => listener(message)};
}

test('only the actual same-origin iframe can issue authenticated requests', async () => {
  const f = panelFixture();
  const data = {channel:'eos-energy-request', id:1, action:'control', values:{enabled:true}};
  await f.send({source:{}, origin:f.origin, data});
  await f.send({source:f.frame.contentWindow, origin:'https://foreign.example', data});
  assert.equal(f.calls.length, 0);
  await f.send({source:f.frame.contentWindow, origin:f.origin, data});
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].language, 'de');
  assert.equal(f.calls[0].type, 'eos_energiezentrale/request');
});

test('HA errors are returned without credentials or raw exception messages', async () => {
  const f = panelFixture();
  f.panel.hass = {locale:{language:'en'}, callWS:async () => {throw {code:'unauthorized', message:'private detail'};}};
  let reply;
  f.frame.contentWindow.postMessage = (data, origin) => {reply = {data,origin};};
  await f.send({source:f.frame.contentWindow, origin:f.origin,
    data:{channel:'eos-energy-request',id:2,action:'snapshot'}});
  assert.equal(reply.data.error, 'unauthorized');
  assert.equal(reply.origin, f.origin);
  assert.ok(!JSON.stringify(reply).includes('private detail'));
});


test('the HA build version propagates to the iframe and changes after an update',()=>{
  const f=panelFixture();
  f.panel.panel={config:{asset_version:'build-one'}};
  assert.ok(f.frame.src.includes('index.html?v=build-one'));
  assert.ok(f.frame.src.includes('lang=de'));
  f.panel.panel={config:{asset_version:'build-two'}};
  assert.ok(f.frame.src.includes('index.html?v=build-two'));
});

test('an early request reports bridge readiness without attempting a missing HA connection',async()=>{
  const f=panelFixture();f.panel.hass=undefined;let reply;
  f.frame.contentWindow.postMessage=data=>{reply=data;};
  await f.send({source:f.frame.contentWindow,origin:f.origin,data:{channel:'eos-energy-request',id:4,action:'language'}});
  assert.equal(reply.error,'bridge_not_ready');
  assert.equal(f.calls.length,0);
});


test('a response from an earlier iframe build is discarded after navigation',async()=>{
  const f=panelFixture();let release,reply;
  f.panel.hass={locale:{language:'de'},callWS:()=>new Promise(resolve=>{release=resolve;})};
  f.frame.contentWindow.postMessage=data=>{reply=data;};
  const request=f.send({source:f.frame.contentWindow,origin:f.origin,data:{channel:'eos-energy-request',id:5,action:'language',client:'old-frame'}});
  f.panel.panel={config:{asset_version:'updated-build'}};
  release({ok:true});await request;
  assert.equal(reply,undefined);
});

test('the iframe identity is echoed so retry cannot consume an old response',async()=>{
  const f=panelFixture();let reply;f.frame.contentWindow.postMessage=data=>{reply=data;};
  await f.send({source:f.frame.contentWindow,origin:f.origin,data:{channel:'eos-energy-request',id:6,action:'snapshot',client:'current-frame'}});
  assert.equal(reply.client,'current-frame');
});

test('browser failures are ignored and never sent or replayed after HA reconnects',async()=>{
  const f=panelFixture();f.panel.hass=undefined;
  const data={channel:'eos-energy-client-event',code:'connection_lost',action:'snapshot',active:true,message:'test-secret'};
  await f.send({source:{},origin:f.origin,data});
  await f.send({source:f.frame.contentWindow,origin:'https://other.test',data});
  assert.equal(f.panel.clientEvents,undefined);
  await f.send({source:f.frame.contentWindow,origin:f.origin,data});
  await f.send({source:f.frame.contentWindow,origin:f.origin,data});
  assert.equal(f.panel.clientEvents,undefined);assert.equal(f.calls.length,0);
  f.panel.hass={callWS:async message=>{f.calls.push(message);return {ok:true};}};
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.calls.length,0);
  assert.ok(!JSON.stringify(f.calls).includes('test-secret'));
});

test('rejected settings forward only allow-listed reason and field names',async()=>{
  const f=panelFixture();let reply;
  f.panel.hass={locale:{language:'de'},callWS:async()=>{throw {code:'invalid_settings',message:'private 96',
    translation_placeholders:{reason:'battery_bounds',fields:'battery_max_soc,battery_min_soc,<img>,'+'x'.repeat(50)}};}};
  f.frame.contentWindow.postMessage=data=>{reply=data;};
  await f.send({source:f.frame.contentWindow,origin:f.origin,data:{channel:'eos-energy-request',id:5,action:'settings',values:{}}});
  assert.equal(reply.error,'invalid_settings');
  assert.equal(reply.reason,'battery_bounds');
  assert.equal(JSON.stringify(reply.fields),'["battery_max_soc","battery_min_soc"]');
  assert.ok(!JSON.stringify(reply).includes('private'));
  f.panel.hass={locale:{language:'de'},callWS:async()=>{throw {code:'invalid_settings',translation_placeholders:{reason:'Bad Reason',fields:7}};}};
  await f.send({source:f.frame.contentWindow,origin:f.origin,data:{channel:'eos-energy-request',id:6,action:'settings',values:{}}});
  assert.equal(reply.reason,undefined);assert.equal(JSON.stringify(reply.fields),'[]');
});

function menuFixture(){
  const f=panelFixture(),sent=[];
  f.frame.contentWindow.postMessage=(data,origin)=>{assert.equal(origin,f.origin);if(data.channel==='eos-energy-menu')sent.push(data.visible);};
  return {...f,sent,menu:(action,from={})=>f.send({source:f.frame.contentWindow,origin:f.origin,data:{channel:'eos-energy-menu',action},...from})};
}

test('the iframe learns whether HA hides its sidebar, and again only when that changes',async()=>{
  const f=menuFixture();
  f.panel.narrow=true;
  assert.deepEqual(f.sent,[],'nothing is sent before the iframe listens');
  await f.menu('state');
  assert.deepEqual(f.sent,[true]);
  // HA hands over a new hass on every state change.
  f.panel.hass={locale:{language:'de'}};f.panel.hass={locale:{language:'de'}};
  assert.deepEqual(f.sent,[true]);
  f.panel.narrow=false;
  assert.deepEqual(f.sent,[true,false]);
  f.panel.hass={locale:{language:'de'},dockedSidebar:'always_hidden'};
  assert.deepEqual(f.sent,[true,false,true]);
});

test('the menu button follows HA: none in kiosk mode or next to the sidebar of the app itself',async()=>{
  for(const extra of [{kioskMode:true},{auth:{external:{config:{hasSidebar:true}}}}]){
    const f=menuFixture();
    f.panel.hass={locale:{language:'de'},...extra};f.panel.narrow=true;
    await f.menu('state');
    assert.deepEqual(f.sent,[false]);
  }
});

test('only the own iframe can open the HA menu; it needs no HA connection and sends no request',async()=>{
  const f=menuFixture();
  f.panel.hass=undefined;f.panel.narrow=true;
  await f.menu('toggle',{source:{}});
  await f.menu('toggle',{origin:'https://foreign.example'});
  await f.menu('unknown');
  assert.equal(f.events.length,0);
  await f.menu('toggle');
  assert.equal(f.events.length,1);
  // HA listens on an ancestor outside the shadow root of the panel.
  assert.equal(f.events[0].type,'hass-toggle-menu');
  assert.equal(f.events[0].bubbles,true);assert.equal(f.events[0].composed,true);
  assert.equal(f.calls.length,0);
});
