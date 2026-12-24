const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

class Element{
  constructor(tag){this.tag=tag;this.children=[];this.textContent='';}
  append(...items){this.children.push(...items);}
  text(){return [this.textContent,...this.children.map(c=>c.text())].join('\n');}
}
function desk(){
  const nodes={'error-banner':new Element('div'),'error-details':new Element('button')};
  nodes['error-banner'].querySelector=()=>nodes.message||(nodes.message=new Element('span'));
  const ctx=vm.createContext({document:{createElement:tag=>new Element(tag),getElementById:id=>nodes[id],querySelector:()=>({content:'isolated-test-token'})},TimelineMath:{layout:()=>({})}});
  const source=fs.readFileSync(path.join(__dirname,'../manju_agent/web/app.js'),'utf8');
  const stop=source.indexOf('\nfor(const b of document.querySelectorAll("[data-view]"))');
  assert.ok(stop>0,'Load real app functions before DOM event registration');
  vm.runInContext(source.slice(0,stop),ctx);
  return {nodes,ctx,render(d,routes={}){const body=new Element('div');ctx.fixture={d,routes,body};vm.runInContext('state={director:fixture.d,routes:fixture.routes};renderDirectorProblem(fixture.body,fixture.d)',ctx);return body;}};
}

test('delivery notice keeps lengthy review evidence in details and counts distinct shots',()=>{
  const {ctx}=desk();
  const summary='画面为午后的图书馆。'.repeat(40);
  const task={action:'review-warning',shot_id:'s6',stage:'video',severity:'critical',message:'第 6 镜 · 关键缺陷 · '+summary};
  const shots=Array.from({length:11},(_,i)=>({shot_id:'s'+(i+1)}));
  const tasks=[task,{...task,stage:'image'},{action:'inspect',shot_id:'s2'}];
  assert.equal(ctx.deliveryNotice(task,shots,tasks),'第 6 镜 · 动态视频 · 关键缺陷');
  tasks.push({...task,shot_id:'s3'});
  assert.equal(ctx.deliveryNotice(task,shots,tasks),'第 6 镜 · 动态视频 · 关键缺陷 · 共 2 镜待复看');
  assert.equal(ctx.warningText({severity:task.severity,summary}),'关键缺陷 · '+summary);
  assert.equal(ctx.deliveryNotice({...task,severity:'unverified'},[],[task]),'成片 · 动态视频 · 未核实');
});

test('episode preview distinguishes remaining slots, shortfalls and settled reservations',()=>{
  const {ctx}=desk();
  ctx.fixture={estimate:{estimated_jobs:187,max_jobs:150,shortfall:37,model_calls:130,model_shortfall:23,
    gpu_tasks:42,gpu_shortfall:0,remaining:{model:107,gpu:60},tts_characters:200,tts_used:0,tts_limit:450,
    tts_shortfall:0,tts_reused:['l1'],tts_receipts:[],model_breakdown:{casting:10,visual:96,writing:0,tts:24,asr:0},pending_casting:10},
    budget:{gross_reserved:{model:14},released_model:5,submitted:{model:9,gpu:5},held:{model:0,gpu:0},
      reserved:{repair:2},remaining:{repair:3},elapsed_seconds:20,limits:{max_runtime_seconds:200}}};
  const text=vm.runInContext('budgetFacts(fixture)',ctx).text();
  assert.match(text,/187\s+150\s+37/);assert.match(text,/130\s+107\s+23/);
  assert.match(text,/预留 14.*核销未用名额 5.*提交 9/);
  assert.match(text,/返工已用 2 次，剩余 3 次/);
  assert.doesNotMatch(text,/NaN|undefined/);
  assert.deepEqual(Array.from(vm.runInContext('budgetGaps(fixture,{max_jobs:37,max_model_calls:20})',ctx)),['项目模型调用缺 3']);
  const changes=vm.runInContext('budgetChanges({approved:{max_jobs:157},previous:{max_jobs:150},increase:{max_jobs:7}})',ctx);
  assert.equal(changes[0],'本版任务数 150 → 157（增加 7）');
});
test('listening status distinguishes disabled recognition, unknown and exhausted requests',()=>{
  const {ctx}=desk();
  for(const [reason,label] of [['submission_unknown','需先对账'],['project_recognition_cap_reached','次数已用完'],
    ['model_not_configured','未配置语音识别'],['unresolved_prior_review','仍未解决'],['no_recognition_budget','未授权']]){
    ctx.fixture={body:new Element('section'),speech:{reason,status:reason==='model_not_configured'?'not_checked':'needs_review'}};
    ctx.fixture.body.querySelector=()=>null;
    ctx.fixture.body.insertBefore=(item,ref)=>{assert.equal(ref,null);ctx.fixture.body.append(item);};
    vm.runInContext('renderAuditStatus(fixture.body,{speech_audit:fixture.speech})',ctx);
    assert.ok(ctx.fixture.body.text().includes(label));
    assert.ok(!ctx.fixture.body.text().includes('时间线匹配'));
  }
});
test('repair statistics distinguish verified results from outstanding work and manual intervention',()=>{
  const app=desk(),body=new Element('div');
  app.ctx.example={body,d:{job_estimate:{estimated_jobs:29,max_jobs:150},
    manual_decisions:{pass:2,reject:3},
    repair_summary:{attempts:3,passed_recheck:1,outcomes:{awaiting_review:1,verified:1,rework:1},
      cause_counts:{motion_drift:2,wrong_state:1}},
    repair_attempts:{first:{shot_id:'s1',remaining:['wrong_state/actor'],newly_reported:['identity_mismatch'],reappeared:['motion_drift']}}}};
  vm.runInContext('renderRepairSummary(example.body,example.d)',app.ctx);
  assert.match(body.text(),/本轮自动返工 3 次/);
  assert.match(body.text(),/项目累计人工决定 5 项/);
  assert.match(body.text(),/复审通过 1 \/ 2 （50%），待复审 1 次/);
  assert.match(body.text(),/动作漂移 2/);assert.match(body.text(),/仍有服装或状态/);
  assert.match(body.text(),/新发现人物身份/);assert.match(body.text(),/人工决定 5 项/);
  assert.match(body.text(),/后续检查再次发现动作漂移/);
  assert.match(body.text(),/29 \/ 150/);
  app.ctx.example={body:new Element('div'),d:{repair_summary:{attempts:1,passed_recheck:0,outcomes:{awaiting_review:1}}}};
  vm.runInContext('renderRepairSummary(example.body,example.d)',app.ctx);
  assert.match(app.ctx.example.body.text(),/尚无复审结果/);
  assert.doesNotMatch(app.ctx.example.body.text(),/NaN|Infinity|undefined|0 \/ 0/);
});
test('legacy capability failure offers ordinary production without isolation',()=>{
  const app=desk(),p={code:'capability_route_unverified',message:'old preserved message',objects:['reference'],evidence:{}};
  const body=app.render({result_state:'blocked',last_problem:p},{reference:{evidence:{records:4,independent_content_passed:0}}});
  assert.match(body.text(),/Qwen 参考生成/);assert.match(body.text(),/已登记 4 条历史记录，独立内容通过 0 条/);
  assert.match(body.text(),/无需先建隔离副本/);assert.match(body.text(),/继续计入原项目预算/);
  assert.ok(!body.text().includes('恢复制作前需要'));
  assert.match(body.text(),/old preserved message/);assert.ok(!body.text().includes('已经通过生产验收'));
});
test('new diagnosis shows real gaps; generic error is text and stale errors disappear',()=>{
  const app=desk(),p={code:'capability_route_unverified',objects:['reference'],evidence:{route_readiness:{records:2,eligible_records:0,record_gaps:[{missing:['environment_not_recorded','independent_content_not_passed']}]}}};
  assert.match(app.render({result_state:'blocked',last_problem:p}).text(),/未记录执行时环境；缺少独立内容验收/);
  const message='<img src=x onerror=fetch("secret")>';
  const generic=app.render({result_state:'blocked',last_problem:{code:'external_service_failed',message}});
  assert.match(generic.text(),/当前阻塞原因/);assert.ok(generic.text().includes(message));
  assert.ok(!generic.children.some(c=>c.tag==='img'));
  assert.equal(app.render({result_state:'delivered',last_problem:p}).children.length,0);
});
test('banner exposes details only for a current blocked director',()=>{
  const app=desk();app.render({result_state:'blocked',last_problem:{code:'capability_route_unverified'}});
  vm.runInContext('error("制作暂停")',app.ctx);assert.equal(app.nodes['error-details'].hidden,false);
  app.render({result_state:'running',last_problem:{code:'old'}});
  vm.runInContext('error("其他操作错误")',app.ctx);assert.equal(app.nodes['error-details'].hidden,true);
});
test('old certificate error is explained without hiding unrelated failures',()=>{
  const app=desk();app.render({result_state:'blocked',last_problem:{code:'capability_route_unverified',message:'old gate'}});
  vm.runInContext('state.error="old gate";error(state.error)',app.ctx);
  assert.match(app.nodes.message.textContent,/旧版生产前置限制已取消/);
  vm.runInContext('error("缺少参考图")',app.ctx);assert.equal(app.nodes.message.textContent,'缺少参考图');
  vm.runInContext('state.error="预算不足";error(state.error)',app.ctx);assert.equal(app.nodes.message.textContent,'预算不足');
  vm.runInContext('state.error="错误：old gate";error(state.error)',app.ctx);assert.match(app.nodes.message.textContent,/旧版生产前置限制已取消/);
});
test('pending queue names only affected shots and offers separate review playback',()=>{
  const app=desk(),body=new Element('section');
  app.ctx.fixture={body};
  vm.runInContext(`state={shots:[{shot_id:'s1',index:1},{shot_id:'s2',index:2}],review_preview:{url:'/media/review'},output:''};
    renderPendingQueue(fixture.body,{remaining_problems:[{objects:['s2'],message:'<script>identity dispute</script>'}]});`,app.ctx);
  assert.match(body.text(),/镜头 02 · 待处理/);assert.ok(!body.text().includes('镜头 01'));
  assert.ok(body.text().includes('<script>identity dispute</script>'));assert.ok(!body.children.some(c=>c.tag==='script'));
  assert.match(body.text(),/查看整集审片预览/);assert.match(body.text(),/独立镜头继续执行/);
  assert.equal(vm.runInContext('filmSource()',app.ctx),'/media/review');
  assert.equal(vm.runInContext('isReviewFilm()',app.ctx),true);
  vm.runInContext(`state.output='/media/final'`,app.ctx);
  assert.equal(vm.runInContext('filmSource()',app.ctx),'/media/final');
  assert.equal(vm.runInContext('isReviewFilm()',app.ctx),false);
});
test('missing preview keeps queue usable and explains encoder failure',()=>{
  const app=desk(),body=new Element('section');app.ctx.fixture={body};
  vm.runInContext(`state={shots:[{shot_id:'s1',index:1}],output:''};
    renderPendingQueue(fixture.body,{remaining_problems:[{objects:['s1'],message:'needs review'}],review_preview_problem:{message:'encoder unavailable'}});`,app.ctx);
  assert.match(body.text(),/审核此镜头/);assert.match(body.text(),/encoder unavailable/);
  assert.ok(!body.text().includes('查看整集审片预览'));
  assert.equal(vm.runInContext('filmSource()',app.ctx),'');
});

test('live batch totals replace an obsolete initial job estimate and do not trigger a run',async()=>{
  const app=desk(),body=new Element('div'),calls=[];
  app.ctx.fixture={body,d:{job_estimate:{estimated_jobs:12,max_jobs:25}},batch:{estimated_jobs:26,max_jobs:26,shortfall:0}};
  app.ctx.openResumePreview=()=>calls.push('preview');
  app.ctx.openProjectBudget=()=>calls.push('budget');
  app.ctx.showPanel=()=>calls.push('panel');
  vm.runInContext('state={repair_batch:fixture.batch}; renderRepairSummary(fixture.body,fixture.d,state.repair_batch)',app.ctx);
  assert.match(body.text(),/预计共 26 项，当前上限 26 项/);
  assert.doesNotMatch(body.text(),/12 \/ 25/);
  await vm.runInContext('openRepairBatch()',app.ctx);
  app.ctx.fixture.batch.shortfall=1;
  await vm.runInContext('openRepairBatch()',app.ctx);
  assert.deepEqual(calls,['preview','panel','budget']);
});
