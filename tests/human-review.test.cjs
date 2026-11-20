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
    api:async(action,data)=>{calls.push([action,data]);state.human_reviews=state.human_reviews.map(v=>v.review_id===data.review_id?{...v,status:data.decision==='pass'?'passed':'rejected'}:v);},refresh:async()=>{}});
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
