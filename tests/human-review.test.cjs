const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
class Element{
  constructor(tag,text='',cls=''){this.tag=tag;this.textContent=text;this.className=cls;this.children=[];this.dataset={};this.disabled=false;}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=[...items];}
  setAttribute(name,value){this[name]=value;}
  querySelectorAll(tag){return this.children.flatMap(c=>[...(c.tag===tag?[c]:[]),...c.querySelectorAll(tag)]);}
  text(){return [this.textContent,...this.children.map(c=>c.text())].join('\n');}
}
function desk(items){
  const nodes=Object.fromEntries(['section-title','section-description','section-actions','section-body','section-inspector'].map(id=>[id,new Element('div')]));
  const el=(...args)=>new Element(...args),button=(text,callback,cls)=>{const b=el('button',text,cls);b.onclick=callback;return b;};
  const calls=[];
  const state={project_id:'fixture',human_reviews:items,phase:'有镜头待审核',busy:false};
  const ctx=vm.createContext({state,console,Map,Set,$:id=>nodes[id],el,button,
    selectedRow:(row,selected)=>row.selected=selected,
    detailHeading:title=>{const body=el('div');nodes['section-inspector'].replaceChildren(el('h2',title),body);return body;},
    emptySection:(title,description)=>nodes['section-body'].append(el('h2',title),el('p',description)),
    changeView:async view=>calls.push(['view',view]),start:async()=>calls.push(['start']),toast:text=>calls.push(['toast',text]),error:text=>calls.push(['error',text]),
    api:async(action,data)=>{calls.push([action,data]);const ids=(data.reviews||[data]).map(v=>v.review_id);state.human_reviews=state.human_reviews.map(v=>ids.includes(v.review_id)?{...v,status:data.decision==='pass'?'passed':'rejected',can_decide:data.decision==='pass'}:v);},refresh:async()=>{}});
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../manju_agent/web/review.js'),'utf8'),ctx);
  return {ctx,nodes,calls,state,render(){vm.runInContext('renderHumanReview()',ctx);}};
}
const item={review_id:'bound-v1',shot_id:'s5',index:5,stage:'clip',status:'pending',can_decide:true,media:'/media/current',action:'look toward monitor',
  references:[{url:'/media/locked',label:'人物定妆基准'}],issues:[{title:'人物长相与定妆基准不一致',expected:'原定妆五官',evidence:'模型认为鼻形和下颌不一致'}],model_summary:'original negative model verdict'};
test('review page shows actual comparison and visible pass/reject without a task dialog',()=>{
  const app=desk([item]);app.render();const body=app.nodes['section-body'].text(),aside=app.nodes['section-inspector'].text();
  assert.match(body,/镜头 05/);assert.match(body,/当前待审版本/);assert.match(body,/人物定妆基准/);
  assert.match(aside,/通过/);assert.match(aside,/不通过/);assert.match(aside,/分镜要求：原定妆五官/);assert.match(aside,/模型看到：模型认为鼻形和下颌不一致/);
  assert.ok(!aside.includes('预算已预留'));assert.ok(!body.includes('任务详情'));
  assert.equal(app.nodes['section-body'].querySelectorAll('video')[0].controls,true);
});
test('the rejection scope names the retained original according to the checked route',()=>{
  const video=desk([{...item,redo_stage:'video'}]);video.render();
  assert.match(video.nodes['section-inspector'].text(),/重做本镜视频，保留有效关键帧/);
  const upscale=desk([{...item,stage:'upscale',redo_stage:'upscale'}]);upscale.render();
  assert.match(upscale.nodes['section-inspector'].text(),/仅重做视频放大，保留有效原片/);
  const drawing=desk([{...item,redo_stage:'image'}]);drawing.render();
  assert.doesNotMatch(drawing.nodes['section-inspector'].text(),/保留有效关键帧/);
});
test('pass submits only current review and advances to the next pending item',async()=>{
  const app=desk([item,{...item,review_id:'bound-v2',shot_id:'s6',index:6}]);app.render();
  await vm.runInContext('submitHumanReview(state.human_reviews[0],"pass")',app.ctx);
  const mutations=app.calls.filter(c=>!['toast','view'].includes(c[0]));assert.equal(mutations.length,1);
  assert.equal(mutations[0][0],'human-review');assert.equal(mutations[0][1].review_id,'bound-v1');assert.equal(mutations[0][1].decision,'pass');
  assert.equal(vm.runInContext('humanReviewSelected',app.ctx),'bound-v2');assert.match(app.nodes['section-body'].text(),/镜头 06/);
});
test('unknown or missing output disables both decisions and explains recovery',()=>{
  const app=desk([{...item,can_decide:false,media:'',disabled_reason:'请求结果尚未核对，需先完成对账'}]);app.render();
  const buttons=app.nodes['section-inspector'].querySelectorAll('button');
  assert.ok(buttons.filter(b=>['通过','不通过'].includes(b.textContent)).every(b=>b.disabled));
  assert.match(app.nodes['section-inspector'].text(),/需先完成对账/);
});
test('batch rejection applies only to explicitly marked, eligible shots and leaves notes attached',async()=>{
  const app=desk([{...item,problem:'返工预算不足'}, {...item,review_id:'second',shot_id:'s6',index:6,stage:'export',note:'old note'},
    {...item,review_id:'third',shot_id:'s7',index:7},{...item,review_id:'unknown',shot_id:'s8',index:8,can_decide:false}]);
  app.render();
  const body=app.nodes['section-body'],actions=app.nodes['section-actions'],detail=app.nodes['section-inspector'];
  assert.match(detail.text(),/返工预算不足/);
  assert.match(detail.text(),/人物长相与定妆基准不一致/);
  const boxes=body.querySelectorAll('input');
  assert.equal(boxes.length,3);
  assert.ok(boxes.every(b=>b.checked===false));
  const note=detail.querySelectorAll('textarea')[0];note.value='first note';note.oninput();
  const batch=actions.querySelectorAll('button').find(b=>b.textContent==='批量不通过');
  assert.equal(batch.disabled,true);
  for(const b of boxes.slice(0,2)){b.checked=true;b.onchange();}
  assert.equal(batch.disabled,false);
  assert.ok(detail.querySelectorAll('button').every(b=>b.disabled));
  assert.ok(actions.querySelectorAll('button').find(b=>b.textContent==='继续制作').disabled);
  await batch.onclick();
  const mutations=app.calls.filter(c=>c[0]!=='toast');
  assert.equal(mutations.length,1);
  assert.deepEqual(JSON.parse(JSON.stringify(mutations[0])),['human-review',{decision:'reject',reviews:[
    {review_id:'bound-v1',note:'first note'},{review_id:'second',note:'old note'}]}]);
  assert.match(body.text(),/镜头 07 · 镜头片段/);
  assert.match(app.nodes['section-description'].text(),/2 个待重做/);
});
test('rejection advances to next actionable shot and warns that a new export needs review',async()=>{
  const app=desk([item,{...item,review_id:'blocked',shot_id:'s6',index:6,can_decide:false},
    {...item,review_id:'last',shot_id:'s7',index:7,stage:'export'}]);
  app.render();
  await vm.runInContext('submitHumanReview(state.human_reviews[0],"reject")',app.ctx);
  assert.equal(vm.runInContext('humanReviewSelected',app.ctx),'last');
  assert.match(app.nodes['section-body'].text(),/新成片仍会逐镜审核/);
  assert.equal(app.calls.filter(c=>c[0]==='start').length,0);
});
