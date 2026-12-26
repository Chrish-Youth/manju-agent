const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const Timeline=require('../manju_agent/web/timeline.js');

const short=[{estimated_duration_seconds:3},{estimated_duration_seconds:9,clip_duration:5}];
const long=[{estimated_duration_seconds:40}];

test('automatic scale fills a short film proportionally and keeps long films scrollable at 48 px/s',()=>{
  const layout=Timeline.layout(short,'auto',960);
  assert.equal(layout.width,960);
  assert.deepEqual(layout.items.map(i=>i.duration*layout.pixelsPerSecond),[360,600]);
  const extended=Timeline.layout(long,'auto',960);
  assert.equal(extended.pixelsPerSecond,48);
  assert.equal(extended.width,1920);
  assert.equal(Timeline.layout([],'auto',960).width,0);
});

test('manual zoom and fit are independent of the automatic scale floor',()=>{
  assert.equal(Timeline.layout(short,'48',960).width,384);
  assert.equal(Timeline.layout(long,'12',960).width,480);
  assert.equal(Timeline.layout(long,'fit',960).pixelsPerSecond,24);
});

// Load just the production helper without registering listeners or starting the desk.
const source=fs.readFileSync(path.join(__dirname,'../manju_agent/web/app.js'),'utf8');
const start=source.indexOf('function tileStatus(');
const stop=source.indexOf('function renderStrip(',start);
assert.ok(start>=0&&stop>start,'Locate tileStatus before filmstrip rendering');
const tileStatus=vm.runInNewContext(source.slice(start,stop)+'\ntileStatus');
const status=(shot,director)=>Array.from(tileStatus(shot,director));

test('adopted defects and shot warnings remain visible without a populated report entry',()=>{
  const shot={shot_id:'s1',image:'frame'};
  assert.deepEqual(status({...shot,director_assessment:{status:'accepted_defective'}}),['待复看','warning']);
  assert.deepEqual(status({...shot,warnings:{image:{}}},{shot_warnings:{s1:{}}}),['待复看','warning']);
});

test('stale and warning states take precedence over manual acceptance, retaining static fallback',()=>{
  const shot={shot_id:'s1',image:'frame',editorial:{status:'accepted_manual'}};
  const fallback={fallback_shots:['s1']};
  const warnings={shot_warnings:{s1:{video:{severity:'critical'}}}};
  assert.deepEqual(status(shot,fallback),['静态回退','fallback']);
  assert.deepEqual(status(shot,warnings),['待复看','warning']);
  assert.deepEqual(status(shot,{...fallback,...warnings}),['静态回退 · 待复看','fallback']);
  assert.deepEqual(status({...shot,stale:true},{...fallback,...warnings}),['待更新','stale']);
});

test('manual acceptance is distinct from generated or pending shots and warnings stay shot-specific',()=>{
  assert.deepEqual(status({editorial:{status:'accepted_manual'}}),['画面已确认','accepted']);
  assert.deepEqual(status({director_assessment:{actor:'user'}}),['画面已确认','accepted']);
  assert.deepEqual(status({warnings:{image:{severity:'critical'}}}),['待复看','warning']);
  const other={fallback_shots:['s2'],shot_warnings:{s2:{image:{severity:'critical'}}}};
  assert.deepEqual(status({shot_id:'s1',image:'frame'},other),['已生成','ready']);
  assert.deepEqual(status({shot_id:'s1'},other),['待制作','pending']);
});
