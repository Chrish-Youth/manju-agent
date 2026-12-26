const test=require('node:test');
const assert=require('node:assert/strict');
const T=require('../manju_agent/web/timeline.js');
const shots=[2,3,5].map(estimated_duration_seconds=>({estimated_duration_seconds}));
test('one time scale produces exact duration ratios and contiguous boundaries',()=>{
  const l=T.layout(shots,48,900);
  assert.deepEqual(l.items.map(x=>x.duration*l.pixelsPerSecond),[96,144,240]);
  assert.deepEqual(l.items.map(x=>[x.start,x.end]),[[0,2],[2,5],[5,10]]);
  assert.equal(l.width,480);
});
test('fit and zoom preserve short-clip proportions without per-clip floors',()=>{
  const l=T.layout([{estimated_duration_seconds:.1},...shots],'fit',1010);
  assert.equal(l.width,1010);
  assert.ok(Math.abs(l.items[0].duration*l.pixelsPerSecond-10)<1e-8);
  assert.equal(T.layout(shots,96).width,960);
});
test('completed clip duration takes precedence; unavailable metadata falls back to plan',()=>{
  const l=T.layout([{estimated_duration_seconds:2,clip_duration:3.25},{estimated_duration_seconds:3,clip_duration:null},{estimated_duration_seconds:5,clip_duration:NaN}]);
  assert.deepEqual(l.items.map(x=>x.duration),[3.25,3,5]);
  assert.equal(l.total,11.25);
});
test('seek boundaries, endpoint, negative and overflowing positions resolve consistently',()=>{
  const {items}=T.layout(shots);
  assert.equal(T.locate(items,2).index,1);
  assert.equal(T.locate(items,5).index,2);
  assert.equal(T.locate(items,10).offset,5);
  assert.equal(T.locate(items,-1).time,0);
  assert.equal(T.locate(items,999).time,10);
  assert.equal(T.locate(items,NaN).time,0);
  assert.equal(T.locate([],1),null);
});
test('only explicit shot jumps tolerate a player rounding back across a fractional cut',()=>{
  const {items}=T.layout([3.583333,3.583333,.012].map(clip_duration=>({clip_duration})));
  assert.equal(T.shotSeekTime(items[0]),0);
  for(const row of items.slice(1)){
    const jump=T.shotSeekTime(row);
    assert.ok(jump>row.start&&jump<row.end);
    assert.equal(T.locate(items,Math.floor(jump*1000)/1000).index,row.index);
    assert.equal(T.locate(items,row.start-.0001).index,row.index-1);
    assert.equal(T.locate(items,row.start).index,row.index);
  }
});
test('ruler keeps fractional endpoint and bounds mark count for long timelines',()=>{
  const ticks=T.ticks(10.15,48);
  assert.equal(ticks.at(-1).time,10.15);
  assert.equal(ticks.at(-1).end,true);
  assert.ok(T.ticks(600,384).length<2100);
  assert.ok(T.ticks(600,2).length<200);
});
test('time formatting carries rounded tenths across minute boundaries',()=>{
  assert.equal(T.format(59.96,true),'01:00.0');
  assert.equal(T.format(2.5,true),'00:02.5');
  assert.equal(T.format(600),'10:00');
  assert.equal(T.layout([],'fit',900).width,0);
});
