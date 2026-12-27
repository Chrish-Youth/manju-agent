/* Project generation settings, explicit cloud checks and receipt-based costs. */
"use strict";

const localGeneration={production_mode:"local",image_model:"",video_model:"",video_resolution:"",audio_mode:""};
let cloudDraft=null, videoMenuKey="", invoiceKey="";
let cloudCheck=null, checkingCloud=false;
const cloudActions={
  make:"一键制作",render:"继续制作",plan:"生成分镜",keyframes:"生成整集关键帧",
  regenerate:"重做画面","regenerate-video":"重做视频","regenerate-voice":"重做配音",
  "generate-look":"生成定妆候选","resume-original":"复核原任务并继续制作",
  "retry-plan":"继续分镜校验","confirm-resume":"按原额度继续制作","resolve-references":"修正并复审分镜"
};

function generationForm(){
  return $("story-cloud").checked&&cloudDraft ? {...cloudDraft} : {...localGeneration};
}

function loadGeneration(data){
  cloudCheck=null;
  const cloud=data.production_mode==="cloud";
  $("story-cloud").checked=cloud;
  $("story-local").checked=!cloud;
  cloudDraft=cloud?Object.fromEntries(Object.keys(localGeneration).map(key=>[key,data[key]||""])):null;
}

function videoModel(options,id){
  return options.video_models?.find(model=>model.id===id);
}

function supportsResolution(model,resolution){
  return !!model&&Object.hasOwn(model.resolutions,resolution);
}

function liveBlocker(model){
  return model?.live_blocker??(model?.audio_mode==="driving"?"驱动音频上传尚未开放，仅支持保存和估价。":"");
}

function priced(options,model,resolution){
  return [options.image_yuan_per_output,model.resolutions[resolution]].every(p=>Number.isFinite(p)&&p>0);
}

// Keep the full catalogue for old drafts and estimates. Only offer usable choices for production.
function selectableVideo(options,model,resolution){
  return supportsResolution(model,resolution)&&(!state.cloud_available||!liveBlocker(model)&&priced(options,model,resolution));
}

function supportsNative(model){
  return model?.id==="wan3.0-video"&&model.api==="wan-video-3.0"&&model.audio_mode==="separate";
}

function matchesAudio(model,f){
  return model.audio_mode===f.audio_mode||(supportsNative(model)&&f.audio_mode==="native_locked");
}

function changeGeneration(target){
  const options=state.cloud_options||{};
  if(target.id==="story-cloud"&&!cloudDraft){
    const model=videoModel(options,options.video_model);
    const initial=selectableVideo(options,model,options.video_resolution)?model:null;
    cloudDraft={production_mode:"cloud",image_model:options.image_model||"",video_model:initial?.id||"",
      video_resolution:options.video_resolution||"",audio_mode:initial?.audio_mode||""};
  }else if(target.name==="video-resolution"){
    cloudDraft.video_resolution=target.value;
    if(!selectableVideo(options,videoModel(options,cloudDraft.video_model),target.value)){
      cloudDraft.video_model="";
      cloudDraft.audio_mode="";
    }
  }else if(target.id==="story-audio-mode"){
    cloudDraft.audio_mode=target.value;
  }else if(target.id==="story-video-model"){
    cloudDraft.video_model=target.value;
    cloudDraft.audio_mode=videoModel(options,target.value)?.audio_mode||"";
  }else if(target.id==="refresh-spec"){
    cloudDraft.image_model=options.image_model||"";
    cloudDraft.audio_mode=videoModel(options,cloudDraft.video_model)?.audio_mode||"";
  }
  changedForm();
}

function yuan(value,unit=""){
  return Number.isFinite(value)?"¥"+value.toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:unit?6:2})+unit:"单价待核对";
}

function videoMenu(options,f,selected){
  const select=$("story-video-model"), resolution=f.video_resolution;
  const models=(options.video_models||[]).filter(m=>!state.cloud_available||selectableVideo(options,m,resolution));
  // A poll must leave an open native dropdown alone.
  const key=JSON.stringify([models,f.video_model,resolution]);
  if(key===videoMenuKey)return;
  videoMenuKey=key;
  select.replaceChildren();
  if(!selected){
    const prompt=el("option",f.video_model?f.video_model+" · 当前不可用":
      models.length?`请选择支持 ${resolution} 的模型`:"无可用模型，请核对配置和单价");
    prompt.disabled=true;prompt.value="";select.append(prompt);
  }
  for(const model of models){
    const supported=supportsResolution(model,resolution);
    const price=supported?yuan(model.resolutions[resolution],"/秒"):"不支持 "+resolution;
    const option=el("option",`${model.label||model.id}　${price}`);
    option.value=model.id;option.disabled=!supported;select.append(option);
  }
  select.value=selected?f.video_model:"";
}

const plannedBasis="已锁定的定妆不重复估算。已有配音按实际时长估算，未配音的镜头可能增加申请秒数。";

function plannedSummary(e){
  return `整集图片 ${e.images} 张，视频逐镜申请共 ${e.seconds} 秒。`;
}

function estimateSummary(f,options,planned){
  const model=videoModel(options,f.video_model), preview=liveBlocker(model)||planned?.reference_total!=null;
  if(planned){
    return [preview?"图像与视频费（仅参考）":"预计图像与视频费",yuan(planned.total??planned.reference_total),
      plannedSummary(planned)];
  }
  if(f.static_only)return ["预计图片费","待分镜","漫画运镜不生成动态视频。分镜完成后按图片张数估算。"];
  const rate=model?.resolutions[f.video_resolution];
  if(!(f.seconds>0))return ["预计视频费","待填时长","图片张数待分镜。"];
  return [preview?"视频费（仅参考）":"预计视频费",Number.isFinite(rate)?yuan(f.seconds*rate):"单价待核对",
    `按目标 ${f.seconds} 秒粗估。图片张数待分镜，之后按各镜申请秒数更新。`];
}

function requiresLocalCopy(){
  return state.project?.production_mode==="cloud"&&!$("story-cloud").checked;
}

function changedSpec(f){
  return state.project&&Object.keys(localGeneration).some(k=>f[k]!==state.project[k]);
}

function legacyLocalSeconds(seconds,f){
  return !!state?.project&&state.project.production_mode!=="cloud"&&
    (f?.production_mode??state.form?.production_mode)!=="cloud"&&
    Number.isFinite(seconds)&&seconds>0&&seconds<=600&&seconds===state.form?.seconds;
}

function validTarget(seconds,f){
  return Number.isInteger(seconds)&&seconds>=1&&seconds<=600||legacyLocalSeconds(seconds,f);
}

function scriptProblem(f){
  if(!validTarget(f.seconds,f))return "目标时长请填写 1 到 600 之间的整数秒。";
  if(!f.name.trim())return "请填写项目名称";
  if(!f.story.trim())return "请填写剧本正文";
  return "";
}

function cloudBlocker(f){
  if(!state.cloud_available)return "此工作台未开放云端制作。保存项目不会上传或扣费。";
  if(state.next_action==="confirm-edits"&&state.current_form)return "请先核对新版分镜，再重新检查云端环境。";
  if(scriptProblem(f))return scriptProblem(f);
  if(!["autonomous","casting_confirm"].includes(f.strategy))return "请选择自主制作或只确认定妆。";
  if(f.static_only)return "云端制作仅支持动态直出，请取消漫画运镜。";
  if(f.hd)return "请先保存原版制作规格。原版交付后可手动放大。";
  const options=state.cloud_options||{}, model=videoModel(options,f.video_model);
  if(!supportsResolution(model,f.video_resolution))return "请选择支持当前清晰度的视频模型。";
  if(options.image_model!==f.image_model||!matchesAudio(model,f))return "模型配置已改变，请核对制作规格。";
  const blocker=liveBlocker(model);
  if(blocker)return blocker;
  if(!priced(options,model,f.video_resolution))
    return "请先配置图片和视频单价，再检查云端环境。";
  if(!state.project_id||state.project?.production_mode!=="cloud"||changedSpec(f)||!state.current_form||formDirty||dirty||
     Object.keys(f).some(k=>f[k]!==state.form[k]))
    return state.generation_locked?"当前草稿与已锁定项目不一致。请重新打开原项目，或复制剧本新建。":"请先保存当前项目，再检查云端环境。";
  return state.generation_error||"";
}

// Bind the check to the same saved draft and rates, even while a dialog is open.
function cloudCheckKey(f,blocker=cloudBlocker(f)){
  return f.production_mode==="cloud"&&!state.busy&&!blocker?
    JSON.stringify([state.project_id,state.casting_scope,state.receipt_scope,state.next_action,
      f,state.cloud_options,state.cost_estimate,state.settings]):"";
}

function renderCloudAccess(f,busy,localCopy){
  const check=$("cloud-check"), results=$("cloud-results");
  const invalid=scriptProblem(f);
  const cloud=f.production_mode==="cloud", blocker=cloud?cloudBlocker(f):"";
  const key=cloudCheckKey(f,blocker);
  if(cloudCheck?.key!==key)cloudCheck=null;
  const result=cloudCheck?.result, ready=!!result?.ok;
  const unverified=ready&&result.permission_unverified===true;
  check.hidden=!cloud||!state.cloud_available;
  results.hidden=!result;
  $("cloud-help").hidden=!result||ready;
  $("check-key").disabled=$("copy-for-model").disabled=busy||checkingCloud;
  const note=$("cloud-note");
  $("plan-only").hidden=cloud||localCopy;
  $("plan-only").disabled=busy||cloud||localCopy||!!invalid;
  $("plan-only").title=invalid;
  $("script-make").hidden=localCopy||cloud&&!key;
  if(check.hidden){
    note.dataset.ready="false";
    note.textContent=localCopy?"请先另存为本地项目再开始制作。原云端项目将保留。":blocker;
  }else{
    check.disabled=busy||checkingCloud||!key;
    check.textContent=checkingCloud?"检查中…":result?"重新检查":"检查云端环境";
    const status=checkingCloud?"云端检查中":unverified?"模型权限未核实":ready?"云端检查通过":result?"检查未通过":"云端待检查";
    $("connection").querySelector("span").textContent=status;
    $("connection").dataset.state=unverified?"preview":ready?"connected":result?"disconnected":"preview";
    const message=state.busy?state.phase||"任务执行中。":blocker||(checkingCloud?"正在检查百炼鉴权和模型权限，尚未提交制作。":
      unverified?"模型权限未核实。可重新检查，或在确认费用时勾选风险提示后继续。":
      ready?"检查通过。制作前请核对费用和上传范围。":result?"检查未通过。"+result.problem:
        "检查仅核对环境和百炼权限，不上传制作素材，不提交生成。");
    if(note.textContent!==message)note.textContent=message;
    note.dataset.ready=String(ready&&!unverified);
    if(key)$("save-project").hidden=true;
  }
  for(const id of ["make","script-make"]){
    $(id).disabled=busy||localCopy||!!invalid||cloud&&!ready;
    $(id).title=invalid||(ready?"核对费用和上传范围":note.textContent);
  }
  check.className=!check.hidden&&key&&!ready?"primary":"secondary";
  $("script-make").className=cloud&&!ready?"secondary":"primary";
}

async function checkCloud(){
  const key=cloudCheckKey(form());
  if(!key||checkingCloud||requestBusy)return;
  checkingCloud=true;
  cloudCheck=null;
  renderGeneration(form());
  try{
    const result=await api("cloud-check",{project_id:state.project_id});
    if(key!==cloudCheckKey(form()))return;
    const checks=result.checks;
    if(!Array.isArray(checks)||!checks.length||result.ok&&(!result.scope||!result.models?.length||
       !result.uploads?.length||!Number.isFinite(result.estimate?.total)||![0,1].includes(result.max_repairs_per_shot)))
      throw new Error("检查信息不完整，请重新检查。");
    const ok=result.ok===true&&checks.every(c=>c.status==="ok"||c.status==="warning");
    const warningCount=checks.filter(c=>c.status==="warning").length;
    const error=checks.find(c=>c.status==="error");
    const problem=error?error.name+" · "+error.message:"请查看检查详情后重试。";
    cloudCheck={key,result:{...result,ok,problem}};
    $("cloud-check-label").textContent="云端检查详情"+(warningCount?" · "+warningCount+" 项提醒":"");
    $("cloud-checks").replaceChildren(...checks.map(c=>{
      const row=el("p",c.name+" · "+c.message);
      row.dataset.status=c.status;
      return row;
    }));
    $("cloud-results").open=!ok;
    return cloudCheck;
  }catch(e){
    if(key!==cloudCheckKey(form()))return;
    cloudCheck={key,result:{ok:false,problem:e.message}};
    $("cloud-check-label").textContent="云端检查详情";
    $("cloud-checks").replaceChildren(el("p",e.message,"cost-unknown"));
    $("cloud-results").open=true;
  }finally{
    checkingCloud=false;
    renderGeneration(form());
  }
}

// An explicit check is never permission to submit. Only the initiating page may
// continue to its normal confirmation dialog, with the same saved project.
async function checkCloudHere(){
  if(checkingCloud||requestBusy||state.busy||$("cloud-confirm").open)return false;
  if(dirty||formDirty){toast("请先保存或放弃修改，再检查云端环境。");return false;}
  const blocker=cloudBlocker(form());
  if(blocker){toast(blocker);return false;}
  const origin=view;
  const pending=checkCloud();
  render();
  const checked=await pending;
  render();
  if(origin!==view)return false;
  if(!checked?.result.ok||checked!==cloudCheck||checked.key!==cloudCheckKey(form())){
    toast(cloudCheck?.result.problem||"项目或配置已变更，请重新检查。");
    return false;
  }
  return true;
}

function cloudRetakeTarget(body){
  const index=state.shots?.findIndex(shot=>body.shot_id?shot.shot_id===body.shot_id:
    body.line_id&&shot.lines?.some(line=>line.line_id===body.line_id))??-1;
  const shot=index>=0?`第 ${index+1} 镜`:body.shot_id;
  return [shot,body.line_id].filter(Boolean).join(" · ");
}

function cloudDetail(label,text){
  const row=el("p",undefined,"cloud-detail");
  row.append(el("strong",label),el("span",text));
  return row;
}

function uploadScope(uploads){
  const row=el("div",undefined,"cloud-detail"), content=el("div");
  row.append(el("strong","上传范围"),content);
  if(uploads.length<=2)content.append(el("p","按需向百炼发送"+uploads.join("、")+"。"));
  else{
    const list=el("ul");
    for(const upload of uploads)list.append(el("li",upload));
    content.append(el("p","按需向百炼发送以下内容"),list);
  }
  content.append(el("p","项目和成片保留在本机。","muted"));
  return row;
}

function confirmCloud(action,result,body={}){
  const dialog=$("cloud-confirm"), e=result.estimate;
  const retake=["regenerate","regenerate-video","regenerate-voice"].includes(action);
  const target=retake?cloudRetakeTarget(body):"";
  $("cloud-title").textContent=["全云端制作",target,cloudActions[action]].filter(Boolean).join(" · ");
  const request=action==="regenerate-video"&&e.video_requests?.[body.shot_id];
  const rate=e.video_yuan_per_second;
  const quoted=Number.isInteger(request?.seconds)&&request.seconds>0&&Number.isFinite(rate)&&rate>0&&
    Number.isFinite(request.video_cost)&&request.video_cost>0;
  const line=quoted?costRow("本镜视频申请粗估",request.seconds,"秒",rate,request.video_cost):el("div",undefined,"cost-line");
  if(!quoted)line.append(el("span",e.planned?"整集图片与视频粗估":"整集视频粗估"),el("strong",yuan(e.total)));
  const video=videoModel(state.cloud_options||{},state.form.video_model);
  const models=result.models.map(id=>video?.label&&video.id===id&&video.label!==id?video.label+"（"+id+"）":id);
  $("cloud-summary").replaceChildren(
    el("strong",state.form.name+" · "+state.form.video_resolution+(state.form.audio_mode==="native_locked"?" · 原生有声":state.form.audio_mode==="driving"?" · 驱动音频":" · 独立配音")),
    el("p",models.join(" · "),"muted"),line,
    ...(quoted?[el("p","仅估算本镜一次视频申请，图片、配音和返工另计。整集参考 "+yuan(e.total)+"。","cloud-estimate-note")]:
      retake?[el("p","以上为整集参考金额。本次重做的新增费用尚未估算。","cloud-scope-note cost-unknown")]:[]),
    el("p",e.planned?(quoted?"":plannedSummary(e))+(state.form.audio_mode==="native_locked"?"对白按语速和停顿估算，无逐句配音。":plannedBasis):
      `按目标 ${e.seconds} 秒估算，图片张数和视频实际申请秒数待分镜确定。`,"cloud-estimate-note"),
    ...(state.form.audio_mode==="native_locked"&&!e.planned?[el("p","先生成分镜。有台词时会停下，绑定角色样音并重新确认后再生成视频。","cloud-scope-note")]:[]),
    uploadScope(result.uploads),
    cloudDetail("自动返工",`每镜关键帧、尾帧和视频共用 ${result.max_repairs_per_shot} 次自动返工，续跑不重置。定妆另计。`),
    el("p","本次操作可能产生费用。整集粗估未计编剧、配音、审核、额外候选与返工。实付以百炼账单为准。","cost-unknown")
  );
  const unverified=result.permission_unverified===true, accept=$("cloud-risk-accept"), submit=$("cloud-submit");
  $("cloud-risk").hidden=!unverified;
  accept.checked=false;
  submit.disabled=unverified;
  accept.onchange=()=>{submit.disabled=unverified&&!accept.checked;};
  return new Promise(resolve=>{
    let confirmed=false;
    dialog.onclose=()=>resolve(confirmed);
    $("cloud-close").onclick=$("cloud-cancel").onclick=()=>dialog.close();
    submit.onclick=()=>{if(unverified&&!accept.checked)return;confirmed=true;dialog.close();};
    dialog.showModal();
  });
}

function canEnhanceCloud(){
  return state.project?.production_mode==="cloud"&&$("story-cloud").checked&&state.project_id&&
    state.output&&!state.hd_output&&state.director_current&&state.current_form&&!state.busy&&!dirty&&!formDirty;
}

async function submitAction(action,body){
  const cloud=$("story-cloud").checked||state.project?.production_mode==="cloud";
  if(cloud&&action==="regenerate-upscale")throw new Error("云端项目的高清精修仅支持在成片页本地放大。");
  if(cloud&&action==="enhance"){
    if(!canEnhanceCloud()||body.project_id!==state.project_id||body.output!==state.output)
      throw new Error("高清精修需要当前项目已交付的原版，请重新打开成片页。");
    cloudCheck=null;
  }
  if(cloud&&Object.hasOwn(cloudActions,action)){
    if($("cloud-confirm").open)return false;
    const checked=cloudCheck;
    if(!checked?.result.ok||checked.key!==cloudCheckKey(form()))
      throw new Error("请回到剧本页保存项目并检查云端环境。");
    if(!await confirmCloud(action,checked.result,body))return false;
    if(checked!==cloudCheck||checked.key!==cloudCheckKey(form()))
      throw new Error("项目或配置已变更，请回到剧本页重新检查。");
    body={...body,cloud_scope:checked.result.scope};
    if(checked.result.permission_unverified===true)body.accept_unverified=true;
    cloudCheck=null;
    renderGeneration(form());
  }
  await api(action,body);
  return true;
}

function renderGeneration(f){
  const cloud=f.production_mode==="cloud", locked=!!state.generation_locked;
  const busy=state.busy||requestBusy, options=state.cloud_options||{};
  const localCopy=requiresLocalCopy();
  const connection=$("connection");
  connection.dataset.state=cloud?"preview":state.comfy;
  connection.querySelector("span").textContent=cloud?"云端未接通":"ComfyUI "+({unchecked:"未检查",checking:"检查中",connected:"已连接",disconnected:"未连接"}[state.comfy]||"未检查");
  $("cloud-generation").hidden=!cloud;
  $("local-generation").hidden=cloud;
  $("local-hd-option").hidden=cloud;
  $("cloud-note").hidden=!cloud&&!localCopy;
  $("dynamic-note").hidden=cloud||localCopy||f.static_only;
  $("locked-note").hidden=!locked;
  $("copy-script").disabled=busy;
  $("generation-status").textContent=cloud?"阿里云百炼":"ComfyUI";
  for(const control of $("script-inspector").querySelectorAll("input,select"))control.disabled=busy||locked;
  const save=$("save-project");
  save.hidden=locked||(!cloud&&!localCopy);
  save.textContent=localCopy?"另存为本地项目":changedSpec(f)?"另存为新项目":state.project_id?"保存项目":"保存为项目";
  save.disabled=busy||!!scriptProblem(f);
  $("seconds-hint").hidden=validTarget(f.seconds,f);
  $("story-seconds").ariaInvalid=String(!validTarget(f.seconds,f));
  renderCloudAccess(f,busy,localCopy);
  if(!cloud)return;
  for(const radio of document.querySelectorAll('[name="video-resolution"]')){
    radio.checked=radio.value===f.video_resolution;
    radio.disabled=busy||locked||!options.video_models?.some(m=>selectableVideo(options,m,radio.value));
  }
  const model=videoModel(options,f.video_model), compatible=supportsResolution(model,f.video_resolution);
  const selected=selectableVideo(options,model,f.video_resolution);
  videoMenu(options,f,selected);
  const audio=$("story-audio-mode");
  if(audio){
    audio.hidden=$("story-audio-label").hidden=!selected||!supportsNative(model);
    audio.disabled=busy||locked;
    audio.value=f.audio_mode;
  }
  $("model-help").textContent=f.audio_mode==="native_locked"?
    "先生成分镜，在角色页绑定样音后再继续。对白采用参考图，构图可能变化。原生音轨随视频生成，开启语音识别可对齐字幕，未开启时估算时间。":selected?model.help||"":"";
  $("model-help").hidden=!$("model-help").textContent;
  const changed=!!options.image_model&&(options.image_model!==f.image_model||(compatible&&!matchesAudio(model,f)));
  const current=Object.keys(f).every(key=>f[key]===state.form[key]);
  const issue=!options.image_model?"云端模型配置不可用，请检查 cloud_models.json。":
    f.video_model&&!compatible?"所选模型不支持当前清晰度。":
    changed?"图片模型或音频参数已改变，请重新核对配置和单价。":current&&state.generation_error||"";
  $("generation-error").hidden=!issue;
  $("generation-error").textContent=issue;
  $("refresh-spec").hidden=locked||!changed;
  $("refresh-spec").disabled=busy;
  $("image-model").textContent=`图片 · ${f.image_model||"未配置"}　${yuan(changed?null:options.image_yuan_per_output,"/张")}`;
  const valid=compatible&&!issue;
  save.disabled=save.disabled||!valid;
  const estimate=$("cost-estimate");
  const planned=current&&state.cost_estimate?.planned&&state.cost_estimate;
  const [label,value,note]=valid?estimateSummary(f,options,planned):
    ["制作前粗估",compatible?"待核对规格":"待选模型","不会自动替换模型或提高分辨率。"];
  const key=JSON.stringify([label,value,note,valid,!!planned]);
  if(estimate.dataset.key!==key){
    estimate.dataset.key=key;
    const heading=el("div",undefined,"cost-line");
    heading.append(el("span",label),el("strong",value));
    const rows=[heading,el("p",note)];
    if(valid){
      const rules=el("details",undefined,"estimate-rules");
      rules.open=!!estimate.querySelector?.("details")?.open;
      rules.append(el("summary","估算说明 · 返工等费用另计"));
      if(planned)rules.append(el("p",f.audio_mode==="native_locked"?"原生对白按语速和停顿逐镜估算，字幕优先采用已开启的语音识别时间。":plannedBasis));
      rules.append(el("p","更换模型、画质或音频后请核对单价。未计额外候选、返工、编剧、配音与审核，实付以百炼账单为准。"));
      rows.push(rules);
    }
    estimate.replaceChildren(...rows);
  }
}

function costRow(label,quantity,unit,rate,amount){
  const row=el("div",undefined,"cost-line");
  const description=el("span",label);
  const unitPrice=Number.isFinite(rate)?" × "+yuan(rate,"/"+unit):"";
  description.append(el("small",`${quantity} ${unit}${unitPrice}`));
  row.append(description,el("b",yuan(amount)));
  return row;
}

function renderProductionCost(){
  const area=$("production-cost"), cost=state.production_cost, project=state.project;
  const report=state.director?.cloud_run_id===cost?.run_id?state.director:null;
  const blocks=report?.cloud_repair_blocks||[];
  const key=JSON.stringify([state.project_id,project,cost,blocks,report?.cloud_simulated]);
  if(key===invoiceKey)return;
  invoiceKey=key;
  area.hidden=!state.project_id;
  area.replaceChildren(el("h3","本次制作费用"));
  if(area.hidden)return;
  if(project?.production_mode!=="cloud"){
    area.append(el("p","本次未调用云端图像或视频模型。编剧、配音及审核费用请查看百炼账单。"));
    return;
  }
  const model=videoModel(state.cloud_options||{},project.video_model);
  area.append(el("p",`${model?.label||project.video_model} · ${project.video_resolution}`));
  if(report?.cloud_simulated)area.append(el("p","离线验收 · 使用模拟回执，未实际扣费。"));
  if(!cost){
    area.append(el("p","暂无本轮制作记录。"));
    return;
  }
  const heading=el("div",undefined,"cost-line cost-total");
  heading.append(el("span",cost.unknown?"已确认部分 · 预计扣费":"本次预计扣费"),el("strong",yuan(cost.total)));
  area.append(heading,
    costRow("图片生成",cost.images,"张",cost.image_yuan_per_output,cost.image_cost),
    costRow("视频生成 · 计费时长",cost.seconds,"秒",cost.video_yuan_per_second,cost.video_cost));
  if(cost.repairs)area.append(el("p",`含 ${cost.repairs} 项返工，${yuan(cost.repair_cost)}。`));
  for(const item of blocks){
    const index=state.shots.findIndex(s=>s.shot_id===item.shot_id);
    const shot=index<0?item.shot_id:`第 ${index+1} 镜`;
    const stage={image:"关键帧重画",tail:"尾帧重画",video:"视频重做"}[item.stage]||"自动返工";
    area.append(el("p",`${shot} · ${stage}未提交。${item.reason}`,"cost-unknown"));
  }
  if(cost.unknown)area.append(el("p",`另有 ${cost.unknown} 项受理或用量待确认，暂未计入。请先核对原任务，不要重新提交。`,"cost-unknown"));
  else if(!cost.images&&!cost.seconds)area.append(el("p","本轮无新增生成。复用、补下载和重新导出不重复计费。"));
  area.append(el("p","未计编剧、配音、审核及优惠抵扣。最终实付以百炼账单为准。"));
  const details=el("details");
  details.append(el("summary","计费与复用规则"),el("p","按本轮首次提交且确认成功的任务去重，未采用的返工也计入。暂停继续沿用同一轮，补下载、复用和重新导出不重复计算。新一轮只统计新增任务。"));
  area.append(details);
}
