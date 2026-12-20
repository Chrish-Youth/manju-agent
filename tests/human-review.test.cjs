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

test('save and continue appears at the last decision and opens a preview only after saving',async()=>{
  const app=desk([item,{...item,shot_id:'s6',index:6,review_id:'second'}]);
  app.ctx.openResumePreview=async()=>app.calls.push(['preview']);
  const preview=()=>app.nodes['section-inspector'].querySelectorAll('input').find(i=>i.id==='save-and-continue');
  const pass=()=>app.nodes['section-inspector'].querySelectorAll('button').find(i=>i.id==='human-review-pass');
  app.render();
  assert.equal(preview(),undefined);
  assert.equal(app.nodes['section-actions'].querySelectorAll('button').find(b=>b.textContent==='继续制作').disabled,true);
  await pass().onclick();
  assert.ok(preview());
  preview().checked=true;
  await pass().onclick();
  assert.deepEqual(app.calls.filter(c=>c[0]!=='toast').map(c=>c[0]),['human-review','human-review','preview']);
  assert.equal(app.calls.some(c=>c[0]==='start'),false);
});

test('execution and unconfirmed submissions cannot display visual decision buttons',()=>{
  const app=desk([{...item,can_decide:false,media:'',disabled_reason:'请先解决执行检查'}]);
  app.render();
  const buttons=app.nodes['section-inspector'].querySelectorAll('button');
  assert.ok(!buttons.some(b=>['通过','不通过'].includes(b.textContent)));
  assert.ok(buttons.some(b=>b.textContent==='查看处理方式'));
});

function recoveryDesk(planning_review){
  const app=desk([]),{ctx,nodes}=app;
  nodes['panel-title']=new Element('h2');
  nodes['panel-body']=new Element('div');
  nodes.panel={open:true};
  Object.assign(ctx,{panelType:'',dirty:false,formDirty:false,closePanel:()=>{},kinds:{},
    api:async(action,payload)=>{app.calls.push([action,JSON.parse(JSON.stringify(payload))]);return {status:'unknown',message:'仍需核对'};}});
  app.state.planning_review=planning_review;
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../manju_agent/web/recovery.js'),'utf8'),ctx);
  return {app,body:nodes['panel-body'],ctx};
}

test('one valid reference option still needs an explicit choice bound to the draft',async()=>{
  const task={project_id:'fixture',scope:'old',story:'<script>story</script>',issues:[
    {object:'s1',field:'outfit_id',character_id:'c1',before:'unknown',options:{dry:'<img>dry'},related:[],proven:null}]};
  const {app,body,ctx}=recoveryDesk(task);
  vm.runInContext('openReferenceReview()',ctx);
  const [select]=body.querySelectorAll('select'),[submit]=body.querySelectorAll('button');
  assert.equal(select.children[0].value,'');
  assert.equal(submit.disabled,true);
  assert.equal(body.querySelectorAll('img').length,0);
  select.value='dry';select.onchange();
  assert.equal(submit.disabled,false);
  await submit.onclick();
  assert.deepEqual(app.calls,[['resolve-references',{project_id:'fixture',scope:'old',confirm:true,choices:{'0':'dry'}}]]);
});

test('undefined facts give a read-only diagnostic, unknown results have no retry-all command',async()=>{
  const {body,ctx,app}=recoveryDesk({project_id:'fixture',scope:'old',story:'text',action:'inspect_reference_conflicts',
    issues:[{object:'s1',field:'outfit_id',before:'alien',options:{},related:[],proven:null}]});
  vm.runInContext('openReferenceReview()',ctx);
  assert.equal(body.querySelectorAll('select').length,0);
  assert.ok(!body.text().includes('确认修正'));
  await vm.runInContext('lookupSubmission({job_id:"job",attempt:2,scope:"bound",logical_id:"s1"})',ctx);
  assert.deepEqual(app.calls,[['reconcile-job',{project_id:'fixture',job_id:'job',attempt:2,scope:'bound'}]]);
  assert.ok(body.text().includes('仍需核对'));
});

test('a rejected upload exposes replacement controls without starting a generation',async()=>{
  const app=desk([{...item,stage:'tail',redo_stage:'replace_tail'}]);app.render();
  app.ctx.openResumePreview=async()=>app.calls.push(['preview']);
  await vm.runInContext('submitHumanReview(state.human_reviews[0],"reject",true)',app.ctx);
  const text=app.nodes['section-inspector'].text();
  for(const action of ['重新选择尾帧','上传新尾帧','解除尾帧绑定'])assert.ok(text.includes(action));
  assert.equal(app.nodes['section-actions'].querySelectorAll('button').find(b=>b.textContent==='继续制作').disabled,true);
  assert.deepEqual(app.calls.filter(c=>c[0]!=='toast').map(c=>c[0]),['human-review']);
  const generated=desk([{...item,stage:'tail',redo_stage:'tail'}]);generated.render();
  assert.match(generated.nodes['section-inspector'].text(),/仅重做尾帧/);
});

test('optional rejection metadata is scoped to the selected item and kept separate from notes',async()=>{
  const app=desk([{...item,review_objects:['inside','key'],review_duration:5}]);app.render();
  const fields=['select','input'].flatMap(tag=>app.nodes['section-inspector'].querySelectorAll(tag));
  for(const [name,value] of Object.entries({code:'wrong_scene_prop',object_id:'key',region:'0.1,0.1，0.8,0.9',at_seconds:'0',end_seconds:'2'})){
    const field=fields.find(i=>i.id==='rework-'+name);field.value=value;field.oninput();
  }
  await vm.runInContext('submitHumanReview(state.human_reviews[0],"reject")',app.ctx);
  const request=JSON.parse(JSON.stringify(app.calls.find(c=>c[0]==='human-review')[1]));
  assert.deepEqual(request.reason,{code:'wrong_scene_prop',object_id:'key',region:[.1,.1,.8,.9],at_seconds:0,end_seconds:2});
  assert.equal(request.note,'');
});

test('a final segment issue seeks by the verified cut offset plus local time',()=>{
  const app=desk([{...item,stage:'export',review_start:7.25,issues:[{...item.issues[0],prop_id:'key',at_seconds:.25}]}]);
  app.render();
  const video=app.nodes['section-body'].querySelectorAll('video')[0];
  video.onloadedmetadata();assert.equal(video.currentTime,7.5);
  video.pause=()=>{};video.currentTime=0;
  const aside=app.nodes['section-inspector'];
  assert.match(aside.text(),/问题对象：key/);
  aside.querySelectorAll('button').find(b=>b.textContent==='定位镜头内 0.25 秒').onclick();
  assert.equal(video.currentTime,7.5);
});

test('prefilled evidence retains a zero timestamp, accepts edits and never attaches to a pass',async()=>{
  const suggestion={code:'identity_mismatch',object_id:'inside',at_seconds:0,end_seconds:.5};
  for(const decision of ['reject','pass']){
    const app=desk([{...item,review_objects:['inside'],review_duration:5,suggested_reason:suggestion}]);
    app.render();
    const fields=['select','input'].flatMap(tag=>app.nodes['section-inspector'].querySelectorAll(tag));
    for(const [name,value] of Object.entries(suggestion)){
      const input=fields.find(i=>i.id==='rework-'+name);
      assert.equal(String(input.value),String(value));
      if(name==='end_seconds'){input.value='0.75';input.oninput();}
    }
    await vm.runInContext('submitHumanReview(state.human_reviews[0],"'+decision+'")',app.ctx);
    const request=JSON.parse(JSON.stringify(app.calls.find(c=>c[0]==='human-review')[1]));
    assert.deepEqual(request.reason,decision==='reject'?{...suggestion,end_seconds:.75}:undefined);
    assert.equal(suggestion.end_seconds,.5);
  }
});

test('a budget-held cut stays inspectable and can return to recovery without accepting it',async()=>{
  const app=desk([{...item,stage:'export'}]);
  app.state.repair_batch={pending:['s5'],shortfall:1};
  app.ctx.openRepairBatch=()=>app.calls.push(['repair-preview']);
  app.render();
  const resume=app.nodes['section-actions'].querySelectorAll('button').find(b=>b.textContent==='核对并继续返工');
  assert.equal(resume.disabled,false);
  assert.match(app.nodes['section-body'].text(),/未通过.*仅供核对/);
  assert.ok(app.nodes['section-body'].querySelectorAll('video')[0].controls);
  await resume.onclick();
  assert.deepEqual(app.calls,[['repair-preview']]);
});

test('only unresolved attempts get a lookup button, while the recovered attempt remains visible',async()=>{
  const {app,body,ctx}=recoveryDesk(null);
  app.state.recovery_tasks=[
    {kind:'recovery',action:'resume-original',stage:'director_review',logical_id:'s1',attempt:1,
     job_id:'recovered-job',scope:'first',recovered:true,message:'继续时复核'},
    {kind:'unknown',action:'reconcile-job',stage:'director_review',logical_id:'s2',attempt:2,
     job_id:'unknown-job',scope:'second',recovered:false,message:'核对请求'}];
  vm.runInContext('renderRecoveryTasks($("panel-body"))',ctx);
  assert.match(body.text(),/recovered-job/);
  assert.match(body.text(),/unknown-job/);
  const buttons=body.querySelectorAll('button').filter(b=>b.textContent==='核对本次请求');
  assert.equal(buttons.length,1);
  await buttons[0].onclick();
  assert.deepEqual(app.calls,[['reconcile-job',{project_id:'fixture',job_id:'unknown-job',attempt:2,scope:'second'}]]);
});

test('a partially invalid casting batch offers repair and cannot submit the good row alone',async()=>{
  const {app,ctx,body}=recoveryDesk(null);
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../manju_agent/web/casting.js'),'utf8'),ctx);
  app.state.casting_tasks=[
    {name:'甲',character_id:'a',message:'已通过',can_confirm:true,confirmation_id:'a1'},
    {name:'乙',character_id:'b',message:'文件失效',can_confirm:false}];
  app.state.casting_blocker='乙 需要重新核对';
  ctx.perform=async(...args)=>app.calls.push(args);
  vm.runInContext('renderCastingQueue($("panel-body"))',ctx);
  assert.match(body.text(),/乙 需要重新核对/);
  assert.equal(body.querySelectorAll('button').filter(b=>b.textContent==='定位角色并补充参考').length,1);
  const check=body.querySelectorAll('input')[0],save=body.querySelectorAll('button').find(b=>b.textContent==='保存本批确认');
  assert(check.disabled);
  check.checked=true;check.onchange();
  assert(save.disabled);
  await save.onclick();
  assert.deepEqual(app.calls,[]);
});
