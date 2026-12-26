/* Project actions always use server-bound identifiers. No arbitrary file paths or retry-all. */
"use strict";
const recoveryLabels={delivery_warning:"待复看",visual:"视觉争议",casting:"角色定妆",planning:"分镜核对",budget:"预算不足",
  execution:"制作检查",listening:"成片听审",unknown:"提交待核对",recovery:"已有提交依据"};

function recoveryPanel(type,title){
  panelType=type;
  $("panel-title").textContent=title;
  const body=$("panel-body");
  body.replaceChildren();
  if(!$("panel").open)$("panel").showModal();
  return body;
}

function recoveryCommand(label,action,data,primary=false){
  const b=button(label,async()=>{
    if(state.busy||b.disabled)return;
    b.disabled=true;
    try{
      if(state.project?.production_mode==="cloud"){
        if(!await submitAction(action,data())){b.disabled=false;return;}
      }else await api(action,data());
      closePanel();
      await refresh();
      if(action==="confirm-resume")await changeView("storyboard");
    }catch(e){
      $("panel-body").append(el("p",e.message,"notice"));
      b.disabled=false;
    }
  },primary?"primary":"secondary");
  return b;
}

function openEditedReview(){
  const review=state.edit_review,project=state.project_id;
  if(!review||state.busy||dirty||savingShot||formDirty)return toast("请先保存修改，再核对新版分镜。");
  const body=recoveryPanel("confirm-edits","核对新版分镜");
  const source=el("details",undefined,"inline-report");
  source.append(el("summary","查看原始剧本"),el("pre",review.source,"report-view"));
  body.append(el("p","请对照原剧本核对人物、动作和台词。确认后以新版台词为准，原剧本不会改写。本次人工复核不上传、不扣费。","muted"),source);
  for(const shot of state.shots){
    const row=el("section",undefined,"recovery-row");
    row.append(el("strong",[`第 ${shot.index} 镜`,shot.framing,shot.camera].filter(Boolean).join(" · ")),
      el("p",shot.action||shot.scene_description));
    for(const line of shot.lines){
      if(Object.hasOwn(review.previous_lines,line.line_id))row.append(el("p","原台词 · "+review.previous_lines[line.line_id],"muted"));
      row.append(el("p",line.speaker+" · "+line.text));
    }
    const prompts=el("details",undefined,"inline-report");
    prompts.append(el("summary","查看画面与视频提示词"),el("pre",[shot.positive_prompt,shot.video_prompt,shot.end_frame_prompt].filter(Boolean).join("\n"),"report-view"));
    row.append(prompts);body.append(row);
  }
  const submit=recoveryCommand("已核对，确认新版分镜","confirm-edits",()=>({
    project_id:project,scope:review.scope,confirm:true
  }),true);
  body.append(el("p",state.project?.production_mode==="cloud"?"确认后请重新检查云端环境，再确认费用并制作。":"确认后可继续制作。","muted"),submit);
}

function openReferenceReview(){
  const task=state.planning_review;
  if(!task||task.submitted)return;
  const body=recoveryPanel("references","核对分镜引用");
  const inspect=task.action==="inspect_reference_conflicts";
  body.append(el("p",inspect?"有引用缺少事实依据，本批只读。请核对角色、服装及时间线，补充原文后再生成分镜。":"请对照原文逐项选择。修正只作用于候选，原始回执会保留。证据不足时请暂缓提交。","muted"));
  const source=el("details",undefined,"inline-report");
  source.append(el("summary","查看原始剧本"),el("pre",task.story,"report-view"));
  body.append(source);
  const labels={character_id:"角色",speaker_id:"说话人",outfit_id:"服装",scene_id:"场景",prop_ids:"道具",dialogue_ids:"对白"};
  const fields=[];
  for(const [index,item] of task.issues.entries()){
    const block=el("section",undefined,"recovery-row"),title=[item.object,item.character_name,item.character_id,labels[item.field]||item.field].filter(Boolean).join(" · ");
    block.append(el("h3",title),el("p","回执引用 "+item.before+"，与冻结事实不符。"));
    if(item.proven){
      block.append(el("p",`候选修正为 ${item.proven} · ${item.options[item.proven]}`,"muted"));
    }else if(inspect){
      block.append(el("p",item.conflict==="missing_fact"?"分镜中有此服装定义，但冻结事实未声明。":
        Object.keys(item.options).length?"可能的引用为 "+Object.keys(item.options).join("、")+"，尚未确认。":"冻结事实与声明表没有共同选项。","notice"));
    }else{
      const select=el("select");
      select.setAttribute("aria-label",title+"的正确引用");
      const prompt=el("option","请选择已核实的对象");prompt.value="";select.append(prompt);
      for(const [id,text] of Object.entries(item.options)){
        const option=el("option",id+" · "+text);option.value=id;select.append(option);
      }
      fields.push([String(index),select]);block.append(select);
      if(!Object.keys(item.options).length)block.append(el("p","没有可核实的匹配项，请检查故事事实和分镜。","notice"));
    }
    for(const [id,claim] of Object.entries(item.evidence||{})){
      const basis={explicit:"原文明示",creative:"创作补充",ambiguous:"原文存疑"}[claim.basis]||"待核实";
      block.append(el("p",[id,basis,...(claim.evidence||[]).map(e=>e.quote)].join(" · "),"muted"));
    }
    if(item.related.length)block.append(el("p",`同步核对 ${item.related.length} 处镜头起止状态。`,"muted"));
    body.append(block);
  }
  if(inspect){
    body.append(button("返回剧本核对",()=>{closePanel();changeView("script");}));
    return;
  }
  const submit=recoveryCommand("确认修正并复审分镜","resolve-references",()=>({
    project_id:task.project_id,scope:task.scope,confirm:true,
    choices:Object.fromEntries(fields.map(([index,select])=>[index,select.value]))
  }),true);
  const validate=()=>{submit.disabled=dirty||formDirty||!fields.length||fields.some(([,select])=>!select.value);};
  for(const [,select] of fields)select.onchange=validate;
  validate();
  body.append(el("p","先复用本地回执，再按原授权额度校验结构、原文、连续性和语义。此操作仅处理分镜。","muted"),submit);
}

function submissionLabel(id){
  return (state.project?.production_mode==="cloud"?"百炼任务编号 ":"ComfyUI 提交编号 ")+id;
}

async function lookupSubmission(task){
  const body=recoveryPanel("lookup","核对提交结果");
  const {job_id,attempt,scope}=task,project_id=state.project_id;
  body.append(el("p",`${task.logical_id} · 第 ${attempt} 次尝试`),el("code",job_id),
              el("p","正在核对本地回执或原服务的队列和历史，不重新提交。","muted"));
  try{
    const result=await api("reconcile-job",{project_id,job_id,attempt,scope});
    if(panelType!=="lookup"||state.project_id!==project_id)return;
    body.append(el("p",result.message,result.status==="unknown"?"notice":""));
    if(result.prompt_id)body.append(el("p",submissionLabel(result.prompt_id)));
    await refresh();
  }catch(e){body.append(el("p",e.message,"notice"));}
  body.append(button("返回任务",()=>showPanel("tasks")));
}

function renderRecoveryTasks(body){
  const tasks=state.recovery_tasks||[];
  if(!tasks.length)return;
  body.append(el("h3","下一步"));
  for(const item of tasks){
    const row=el("section",undefined,"recovery-row");
    const label=item.action==="resume-preview"?"自动返工":recoveryLabels[item.kind]||"待处理";
    row.append(el("strong",label),el("p",item.message));
    if(item.action==="reconcile-job"||item.action==="resume-original"){
      const details=el("details",undefined,"inline-report");
      details.append(el("summary",`${kinds[item.stage]||item.stage} · ${item.logical_id} · 第 ${item.attempt} 次尝试 · 查看对账依据`),
        el("code",item.job_id),el("p",item.recovered?"提交依据已核实，仍需复核原任务。":"未核实本次提交，不会自动重发。"));
      if(item.prompt_id)details.append(el("p",submissionLabel(item.prompt_id)));
      if(item.last_lookup)details.append(el("p","上次手动核对 · "+({located:"当时已匹配提交",receipt:"当时已找到回执",unknown:"当时尚未找到回执"})[item.last_lookup]));
      row.append(details);
      if(item.action==="reconcile-job")row.append(button("核对本次请求",()=>lookupSubmission(item)));
    }else if(item.action==="replace-tail")row.append(button("处理尾帧",()=>{closePanel();openTailTask(item);}));
    else if(item.action==="confirm-edits")row.append(button("核对新版分镜",openEditedReview));
    else if(item.action==="resolve-references")row.append(button("查看引用差异",openReferenceReview));
    else if(item.action==="retry-plan")row.append(recoveryCommand("继续分镜校验","retry-plan",()=>({
      project_id:state.project_id,scope:state.planning_review.scope})));
    else if(item.action==="human-review")row.append(button("逐镜审核",()=>{closePanel();openHumanReview();}));
    else if(item.action==="review-warning")row.append(button("复看此项",()=>{closePanel();openHumanReview(item.shot_id,item.review_id);}));
    else if(item.action==="casting")row.append(button("查看角色候选",()=>{closePanel();libraryMode=false;changeView("characters");}));
    else if(item.action==="episode-budget")row.append(button("核对本集额度",openProjectBudget));
    else if(item.action==="resume-preview")row.append(button("预览并继续返工",openResumePreview));
    else if(item.action==="listening-review")row.append(button("核对台词和原声",openListeningReview));
    else if(item.code)row.append(el("small",item.code,"muted"));
    body.append(row);
  }
}

async function openResumePreview(){
  if(state.busy||dirty||formDirty){toast("请先保存修改，等待当前制作结束。");return;}
  if(pendingTail())return openTailTask(pendingTail());
  const project_id=state.project_id,body=recoveryPanel("resume","继续制作前核对");
  body.append(el("p","正在核对当前分镜、已保存的决定和预算…","muted"));
  try{
    const result=await api("resume-preview",{project_id});
    if(panelType!=="resume"||state.project_id!==project_id)return;
    const e=result.estimate;
    body.replaceChildren();
    body.append(el("h3",e.repair_batch?"待自动返工 · 原片未通过":"本批审核已保存"),el("p",`通过 ${result.passed.length} 镜 · 待重做 ${result.redo.length} 镜`));
    if(result.redo.length)body.append(el("p","重做镜头 "+result.redo.join("、")));
    body.append(el("p",`本版已登记 ${e.registered} 项 · 预计新增登记 ${e.additional_jobs} 项`),
      el("p",`可尝试复用 ${e.possible_existing_tasks} 项任务与 ${e.possible_review_reuse} 项审核。复用前仍会校验文件和审核依据。`),
      el("p",`预计模型调用 ${e.model_calls} 次，剩余 ${e.remaining.model} 次。GPU 任务 ${e.gpu_tasks} 次，剩余 ${e.remaining.gpu} 次。配音 ${e.tts_characters} 字。`),
      el("p","补审和返工仍受原额度限制。继续制作不会增加上限，也不会重发未知请求。","muted"));
    for(const message of result.blockers)body.append(el("p",message,"notice"));
    const actions=el("div",undefined,"panel-actions");
    if(result.confirmation_id&&!result.blockers.length){
      actions.append(recoveryCommand("按原额度继续制作","confirm-resume",()=>({
        project_id,confirmation_id:result.confirmation_id,confirmed:true}),true));
    }
    actions.append(button("查看任务和预算",()=>showPanel("tasks")),button("稍后继续",closePanel));
    body.append(actions);
  }catch(e){body.replaceChildren(el("p",e.message,"notice"),button("查看任务",()=>showPanel("tasks")));}
}
