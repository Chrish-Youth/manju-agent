/* Approved director workbench: real project state, locally hosted media, existing CLI production. */
"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="workbench-token"]').content;
let state = null, view = "storyboard", selected = 0, dirty = false, formDirty = false;
let inspectorKey = "", stripKey = "", previewKey = "", draftTimer, toastTimer, panelType = "";
let playing = false, elapsed = 0, previewTimer = null, dismissedError = "", requestBusy = false;
let timelineLayout=TimelineMath.layout([]), timelineHighlight=-1, pendingSeek=null, seekSerial=0, scrubTime=null;
const frames = ["远景（LS）", "全景（FS）", "中景（MS）", "近景（MCU）", "特写（CU）", "大特写（ECU）"];
const cameras = ["固定机位", "缓慢推近", "轻微推近", "缓慢拉远", "向左平移", "向右平移"];
const states = {planned:"等待",submitting:"提交中",queued:"排队中",running:"生成中",validating:"检查中",succeeded:"已完成",failed:"失败",unknown:"结果待核对"};
const kinds = {image:"画面",image_candidate:"修复候选",image_review:"关键帧质检",tts:"配音",end_frame:"尾帧",video_prompt:"H3 提示词",video:"动态视频",video_review:"视频抽帧检查",video_candidate:"视频重做候选",upscale:"视频放大",clip:"镜头片段",export:"成片",plan:"分镜"};
Object.assign(kinds,{look_candidate:"定妆候选",director_review:"导演视觉检查",prompt_semantic_review:"提示词事实复核",delivery_audit:"成片技术检查",speech_audit:"音频内容核对",review_preview:"审片预览"});
const directorStages={identity_generation:"人物定妆",outfit_generation:"服装状态",identity:"人物检查",outfit:"服装检查",image:"关键帧",tail:"尾帧",video:"动态视频",upscale:"放大",export:"整集检查",constraints:"能力约束与拆镜",shots:"逐镜制作",casting_confirmation:"定妆待确认",paused:"已暂停",stopped:"已停止",blocked:"有待处理问题",delivered:"交付完成",keyframes_complete:"关键帧就绪"};
Object.assign(directorStages,{needs_review:"待审镜头队列",review_preview:"合成审片预览"});
function el(tag, text, cls) { const node = document.createElement(tag); if (text !== undefined) node.textContent=text; if (cls) node.className=cls; return node; }
function icon(name) { const svg=document.createElementNS("http://www.w3.org/2000/svg","svg"); const use=document.createElementNS(svg.namespaceURI,"use"); use.setAttribute("href", "#i-"+name); svg.append(use); return svg; }
function button(text, callback, cls="secondary") { const b=el("button",text,cls);b.type="button";b.onclick=callback;return b; }
function toast(text) { clearTimeout(toastTimer);$("toast").textContent=text;$("toast").hidden=false;toastTimer=setTimeout(()=>$("toast").hidden=true,3600); }
function displayError(text){
  const p=state?.director?.last_problem;
  const sameProblem=p?.message&&String(text).replace(/^错误[:：]\s*/,"").trim()===p.message.trim();
  return text===state?.error&&sameProblem&&["capability_route_unverified","capability_profile_unverified"].includes(p?.code)?"旧版生产前置限制已取消，可点击任务详情中的继续制作。生成与返工按当前项目预算计数。":text;
}
function error(text) { const banner=$("error-banner");banner.querySelector("span").textContent=displayError(text);$("error-details").hidden=!(state?.director?.result_state==="blocked"&&state.director.last_problem);banner.hidden=false; }
async function api(action, body) {
  if(["new","project","copy_script","save_project","settings","edit","restore-draft","confirm-edits"].includes(action))cloudCheck=null;
  const response=await fetch("/api/"+action,{method:body===undefined?"GET":"POST",headers:{"X-Workbench-Token":token,"Content-Type":"application/json"},body:body===undefined?undefined:JSON.stringify(body)});
  const data=await response.json();if(!response.ok)throw new Error(data.error||"操作未完成");
  if(["human-review","approve-quality","set-reference","clear-reference","approve-video",
      "approve-keyframe","approve-episode"].includes(action))cloudCheck=null;
  return data;
}
async function perform(action, body={}, message="") {
  try { if(!await submitAction(action,body))return false; if(message)toast(message); await refresh();return true; }
  catch(e) {
    if(state?.project?.production_mode==="cloud"&&Object.hasOwn(cloudActions,action))toast(e.message);
    error(e.message);return false;
  }
}
function form() { return {name:$("story-name").value,story:$("story-text").value,seconds:Number($("story-seconds").value),aspect:$("story-aspect").value,hd:!$("story-cloud").checked&&$("story-hd").checked,static_only:$("story-static").checked,strategy:$("story-strategy").value,...generationForm()}; }
function loadForm(data) {
  $("story-name").value=data.name;$("story-text").value=data.story;$("story-text").setSelectionRange(0,0);
  $("story-seconds").value=data.seconds;$("story-aspect").value=data.aspect;$("story-static").checked=data.static_only;
  $("story-hd").checked=data.production_mode!=="cloud"&&!!data.hd;$("story-strategy").value=data.strategy||"manual";
  $("draft-status").textContent="草稿会自动保存到本机";
  $("script-inspector").querySelector(".generation-body").scrollTop=0;
  loadGeneration(data);formDirty=false;updateFormLabels();
}
function needsCloudCheck(){
  return $("story-cloud").checked&&!cloudCheck?.result?.ok&&!state.busy;
}
function updateDraftSummary(f,progress="") {
  const mode=view==="script"?f:state.project||f;
  $("mode-label").textContent=mode.production_mode==="cloud"?["全云端",mode.video_resolution].filter(Boolean).join(" · "):"本地制作";
  const cloud=f.production_mode==="cloud";
  // A draft may already have incompatible local choices. Leave a way to clear them.
  $("static-option").hidden=cloud&&!f.static_only;
  const manual=$("story-strategy").querySelector('[value="manual"]');
  manual.disabled=cloud;
  manual.hidden=cloud&&f.strategy!=="manual";
  $("strategy-help").textContent=f.strategy==="manual"?"手动确认关键步骤，保留人工采用流程。":
    f.strategy==="casting_confirm"?"先确认角色定妆，之后由导演自动制作。":"需要视觉模型，自动检查画面并优先保留已确认的角色。";
  const summary=$("progress-summary");
  if(!state.shots.length&&!state.busy&&state.phase==="等待剧本"){
    progress=!f.story.trim()?"等待剧本":!f.name.trim()?"请填写项目名称":
      !$("save-project").hidden?"剧本已填写 · 待保存为项目":
      cloud?$("connection").querySelector("span").textContent:"剧本已填写 · 待制作";
  }
  if(progress&&summary.textContent!==progress){
    summary.textContent=progress;
    summary.title=progress;
  }
}
function updateFormLabels() {
  const f=form();$("word-count").textContent=f.story.length.toLocaleString()+" / 50,000 字";
  renderGeneration(f);
  updateDraftSummary(f);
  $("story-hd").disabled=f.static_only||f.strategy==="manual";
  $("project-title").textContent=f.name||"未命名漫剧";
  $("project-title").title=$("project-title").textContent+" · 编辑剧本";
  $("project-meta").textContent=`目标 ${f.seconds||0} 秒 · ${{"9:16":"竖屏","16:9":"横屏","1:1":"方形"}[f.aspect]} ${f.aspect}`;
}
let draftRequest=Promise.resolve();
async function saveScriptDraft(){
  const data=form();
  draftRequest=draftRequest.catch(()=>{}).then(()=>api("draft",data));
  await draftRequest;
  if(JSON.stringify(form())===JSON.stringify(data)){
    formDirty=false;
    $("draft-status").textContent="草稿已保存到本机";
  }
}
function changedForm() {
  const f=form();
  cloudCheck=null;formDirty=true;updateFormLabels();clearTimeout(draftTimer);$("draft-status").textContent="正在保存草稿…";
  if(!validTarget(f.seconds,f)){$("draft-status").textContent="请修正目标时长，草稿尚未保存";return;}
  draftTimer=setTimeout(async()=>{try{await saveScriptDraft();}catch(e){$("draft-status").textContent="草稿尚未保存";error(e.message);}},700);
}
async function saveScriptProject(action){
  if(state.busy||requestBusy||checkingCloud)return;
  const current=form();
  if(!validTarget(current.seconds,current))return $("story-seconds").focus();
  clearTimeout(draftTimer);
  requestBusy=true;render();
  await draftRequest.catch(()=>{});
  const ok=await perform(action,{form:form()});
  requestBusy=false;
  if(ok){
    loadForm(state.form);
    selected=0;inspectorKey=previewKey=stripKey="";resetSection();
    $("draft-status").textContent=action==="copy_script"?"已复制到新草稿":"项目已保存到本机";
  }else if(formDirty)changedForm();
  render();
}
function shot() { return state?.shots[selected]; }
function framingLabel(value) { return value||"按提示词构图"; }
function time(value) { const secs=Math.max(0,Math.floor(value));return `${String(Math.floor(secs/60)).padStart(2,"0")}:${String(secs%60).padStart(2,"0")}`; }
function selectOption(id,value,options) {
  const target=$(id);target.replaceChildren();
  for(const option of [...new Set([value,...options])]) {let label=id==="framing"?framingLabel(option):option||"沿用提示词";if(id==="framing"&&option.length>12){const match=option.match(/大特写|特写|远景|全景|中景|近景/);if(match)label=match[0]+"（原构图）";}const node=el("option",label);node.value=option;node.title=option;target.append(node);}
  target.value=value;
  target.title=value;
}
let savingShot=false, editRevision=0;
function updateShotActions(){
  const duration=$("duration");
  const invalid=dirty&&!duration.validity.valid;
  duration.setAttribute("aria-invalid",String(invalid));
  if(invalid)$("duration-hint").textContent=`请输入 ${duration.min} 至 ${duration.max} 秒的镜头时长`;
  $("duration-hint").hidden=!invalid;
  $("shot-edit-actions").hidden=!dirty;
  $("discard-shot").disabled=savingShot||requestBusy;
  $("save-shot").disabled=savingShot||requestBusy||invalid||(state.busy&&state.production_strategy==="manual");
  $("save-shot").textContent=savingShot?"保存中…":"保存修改";
}
function setDirty() {
  const first=!dirty;
  dirty=true;editRevision++;updateShotActions();
  if(first){
    $("check-for-redo").hidden=true;
    if($("story-cloud").checked){
      cloudCheck=null;
      $("redo").disabled=$("redo-video").disabled=true;
    }
    const field=document.activeElement;
    if(field?.closest(".inspector-body"))field.scrollIntoView({block:"nearest"});
  }
  $("edit-note").textContent="保存后需重新制作相关素材";
  $("edit-note").classList.add("dirty");
}
function discardShot(){
  if(!dirty||savingShot||requestBusy)return;
  fillInspector(true);render();
  toast("已放弃本镜未保存的修改");
}
function fillInspector(force=false) {
  const s=shot();const key=JSON.stringify([state.project_id,s]);
  if(!force&&(dirty||key===inspectorKey))return;
  inspectorKey=key;dirty=false;
  $("shot-count").textContent=`${String(s?selected+1:0).padStart(2,"0")} / ${String(state.shots.length).padStart(2,"0")}`;
  selectOption("framing",s?.framing||"",frames);selectOption("camera",s?.camera||"固定机位",cameras);
  selectOption("lighting",s?.lighting||"",["","低调光","柔和自然光","逆光","暖色侧光","霓虹夜景"]);
  selectOption("mood",s?.mood||"",["","紧张","平静","疑惑","悲伤","温暖","喜悦"]);
  $("action").value=s?.action||"";$("prompt").value=s?.positive_prompt||"";
  const seconds=s?.estimated_duration_seconds||5;
  // The saved plan can contain sub-frame precision. Never round it when editing another field.
  $("duration").min=String(Math.min(0.1,seconds));$("duration").value=seconds;
  fillProduction(s);
  $("dialogue-count").textContent=s?.lines.length?`${s.lines.length} 句`:"无台词";
  const fields=$("dialogue-fields");fields.replaceChildren();
  if(!s?.lines.length) fields.append(el("p",s?"这个镜头没有台词。":"生成分镜后，可在这里编辑台词。","muted"));
  for(const line of s?.lines||[]) {
    const label=el("label");label.append(el("span",line.speaker));const input=el("textarea");input.maxLength=600;input.value=line.text;input.dataset.line=line.line_id;input.setAttribute("aria-label",line.speaker+"的台词");input.oninput=setDirty;label.append(input);fields.append(label);
  }
  $("edit-note").classList.remove("dirty");$("edit-note").textContent=s?.stale?"画面为上一版 · 修改待制作":"修改后需重新生成";
}
async function saveShot() {
  if(savingShot)return false;
  if(!dirty)return true;
  const s=shot();if(!s)return false;
  if(!$("duration").validity.valid){
    $("duration").closest("details").open=true;
    $("duration").focus();updateShotActions();return false;
  }
  if(requestBusy||(state.busy&&state.production_strategy==="manual"))return false;
  const body={shot_id:s.shot_id,framing:$("framing").value,camera:$("camera").value,lighting:$("lighting").value,mood:$("mood").value,action:$("action").value,duration:Number($("duration").value),lines:[...$("dialogue-fields").querySelectorAll("textarea")].map(t=>({line_id:t.dataset.line,text:t.value}))};
  // A prompt is sent only if the user actually edited it: managed director notes must not accumulate.
  if($("prompt").value!==s.positive_prompt)body.positive_prompt=$("prompt").value;
  Object.assign(body,productionFields());
  Object.assign(body,shotCastFields());
  const revision=editRevision;
  savingShot=true;updateShotActions();
  try {
    await api("edit",body);
    if(revision===editRevision){dirty=false;inspectorKey="";}
    await refresh();
    if(revision!==editRevision){toast("已保存上一版，最新修改仍待保存");return false;}
    toast(state.edit_review?"修改已保存，请核对新版分镜后继续制作":"修改已保存，制作时会更新相关素材");return true;
  }catch(e){error(e.message);return false;}
  finally{savingShot=false;updateShotActions();}
}
async function selectShot(index, reveal=true) {
  if(!state?.shots.length||savingShot||dirty&&!await saveShot())return false;
  selected=Math.max(0,Math.min(index,state.shots.length-1));stopPlayback();inspectorKey="";previewKey="";
  qualityPreview=null;
  await api("select-shot",{index:selected});render();
  if(view==="images")$("keyframe-grid").querySelector('[aria-current="true"]')?.scrollIntoView({block:"nearest"});
  if(reveal)$("shot-strip").querySelector(".selected")?.scrollIntoView({block:"nearest",inline:"nearest",behavior:"instant"});
  return true;
}
function fitFrame() {
  const well=document.querySelector(".frame-well");if(!well||!state||view==="script"||sectionViews.includes(view))return;
  const [a,b]=state.plan_aspect.split(":").map(Number);const ratio=a/b;
  let height=Math.max(1,well.clientHeight-6),width=height*ratio;
  if(width>well.clientWidth-18){width=Math.max(1,well.clientWidth-18);height=width/ratio;}
  if($("zoom").value==="100"&&shot()?.image){width=720;height=width/ratio;}
  $("preview-frame").style.width=Math.round(width)+"px";$("preview-frame").style.height=Math.round(height)+"px";
}
let hdPreview="";
function filmSource(){return hdPreview&&hdPreview===state.hd_output?hdPreview:state.output||state.review_preview?.url||"";}
function isReviewFilm(){return !state.output&&Boolean(state.review_preview?.url);}
function updatePreview() {
  const s=shot();const film=view==="film",candidate=!film&&qualityPreview?.project===state.project_id&&qualityPreview?.shot===s?.shot_id?qualityPreview:null;const src=film?filmSource():(candidate?.image||s?.image||"");const clip=film?filmSource():(view==="images"||candidate?"":s?.clip||"");
  const reviews=(state.human_reviews||[]).filter(v=>v.shot_id===s?.shot_id);
  const key=JSON.stringify([state.project_id,selected,view,src,clip,state.plan_aspect,s?.stale,s?.framing,s?.action,s?.scene_description,s?.estimated_duration_seconds,s?.clip_duration,
    s?.director_assessment?.status,s?.warnings,state.direct_size,state.hd_size,reviews.map(v=>v.status)]);
  if(key===previewKey){fitFrame();return;}previewKey=key;stopPlayback();elapsed=0;pendingSeek=null;
  $("shot-number").textContent=film?(isReviewFilm()?"整集审片预览":state.hd_output&&src===state.hd_output?"高清精修版":"最终成片"):s?`镜头 ${String(selected+1).padStart(2,"0")}`:"从一个故事开始";
  if(film&&state.project?.production_mode==="cloud"&&state.output){
    const hd=src===state.hd_output, size=hd?state.hd_size:state.direct_size;
    $("shot-number").textContent=(hd?"本地放大版":"原版")+(size?" · "+size.join("×"):"");
  }
  $("shot-framing").textContent=film?state.form.name:s?framingLabel(s.framing):"你的第一部漫剧";
  $("shot-framing").title=film?"":s?.scene_description||"";
  $("preview-heading").textContent=film?"成片预览":"导演工作台";
  $("shot-action").textContent=film?(isReviewFilm()?"待审候选和占位镜头均有标记，可先检查整集节奏。":state.shots.length?`${state.shots.length} 个镜头 · ${state.plan_aspect}`:""):s?.action||"把剧本粘贴进来，让每个镜头有自己的画面和声音。";
  $("shot-state").textContent=film?(src?"成片已导出":"等待制作成片"):candidate?"预览"+candidate.label:s?.stale?"上一版画面 · 待更新":s?(s.director_assessment?`Agent ${s.director_assessment.status==="accepted_defective"?"采用有缺陷画面":"已检查并采用"}`:s.quality?"画面质检 · "+qualityLabels[s.quality.status]:src?"画面已生成":"等待生成画面"):"";
  $("aspect-badge").textContent=state.plan_aspect;
  if(!film&&s?.director_assessment)$("shot-state").textContent=s.director_assessment.actor==="user"?"画面已人工审核通过":s.director_assessment.status==="accepted_defective"?"画面有缺陷，已记录采用":"画面已检查并采用";
  if(!film&&Object.keys(s?.warnings||{}).length)$("shot-state").textContent="待人工复看 · 可单镜重做";
  if(!film&&reviews.length)$("shot-state").textContent+=reviews.some(v=>v.status==="rejected")?" · 已排入重做":reviews.every(v=>v.status==="passed")?" · 人工通过已保存，待继续制作":" · 本镜有待处理项";
  if(film&&isReviewFilm())$("shot-state").textContent="仅供审片 · 未正式采用";
  const image=$("preview-image"),video=$("preview-video");image.hidden=!src||film;video.hidden=!src||!film;
  if(src&&!film)image.src=src;else image.removeAttribute("src");
  video.pause();if(clip){video.src=clip;video.poster=film?"":src;video.dataset.clip=clip;}else{video.removeAttribute("src");video.removeAttribute("poster");delete video.dataset.clip;video.load();}
  const empty=$("frame-empty");empty.hidden=Boolean(src);
  empty.querySelector("span").textContent=film?"成片尚未生成":s?"这个镜头正在等一张画面":"画面将在这里出现";
  empty.querySelector("small").textContent=s?"点击一键制作，生成画面和声音":"先放入剧本，再开始制作";
  $("empty-script").textContent=s?"一键制作":"放入剧本";
  $("preview-caption").hidden=!src||film;$("preview-caption").textContent=s?`镜头 ${String(selected+1).padStart(2,"0")} · ${framingLabel(s.framing)} · ${Number(TimelineMath.duration(s).toFixed(2))} 秒`:"";
  updateClock();fitFrame();
}
function tileStatus(s,director) {
  if(s.stale)return ["待更新","stale"];
  const fallback=director?.fallback_shots?.includes(s.shot_id);
  const warning=s.director_assessment?.status==="accepted_defective"||
    Object.keys(director?.shot_warnings?.[s.shot_id]||{}).length>0||Object.keys(s.warnings||{}).length>0;
  if(fallback)return [warning?"静态回退 · 待复看":"静态回退","fallback"];
  if(warning)return ["待复看","warning"];
  if(s.director_assessment?.actor==="user"||s.editorial?.status==="accepted_manual")return ["画面已确认","accepted"];
  return s.image?["已生成","ready"]:["待制作","pending"];
}
function renderStrip() {
  const viewport=$("timeline-scroll"),scale=$("timeline-scale").value;
  if(!viewport.clientWidth)return;
  const statuses=state.shots.map(s=>tileStatus(s,state.director_current?state.director:null));
  const key=JSON.stringify([state.project_id,scale,viewport.clientWidth,statuses,state.shots.map(s=>[s.shot_id,s.image,s.framing,s.action,s.scene_description,s.clip,s.estimated_duration_seconds,s.clip_duration])]);
  if(key===stripKey){updateTimelineCursor();return;}stripKey=key;
  const oldScale=timelineLayout.pixelsPerSecond,anchor=viewport.scrollLeft/oldScale;
  const focused=$("shot-strip").contains(document.activeElement)?document.activeElement.dataset.index:null;
  timelineLayout=TimelineMath.layout(state.shots,scale,viewport.clientWidth);
  const strip=$("shot-strip"),ruler=$("timeline-ruler");strip.replaceChildren();ruler.replaceChildren();timelineHighlight=-1;
  $("timeline-content").style.setProperty("--timeline-length",timelineLayout.width+"px");
  $("timeline-scroll").classList.toggle("empty",!state.shots.length);
  if(!state.shots.length){strip.append(el("div","每一个镜头，都从你的故事开始。","timeline-empty"));updateTimelineCursor();return;}
  for(const mark of TimelineMath.ticks(timelineLayout.total,timelineLayout.pixelsPerSecond)){
    const tick=el("span",undefined,"time-tick"+(mark.major?" major":"")+(mark.end?" end":"")+(mark.time===0?" origin":""));tick.style.left=mark.time*timelineLayout.pixelsPerSecond+"px";
    if(mark.major){const label=el("span",TimelineMath.format(mark.time,mark.time%1!==0));if(!mark.end&&mark.time>0&&(timelineLayout.total-mark.time)*timelineLayout.pixelsPerSecond<50)label.hidden=true;tick.append(label);}ruler.append(tick);
  }
  for(const [index,s] of state.shots.entries()) {
    const row=timelineLayout.items[index],width=row.duration*timelineLayout.pixelsPerSecond;
    const tile=el("button",undefined,"shot-tile"+(width<135?" compact":"")+(width<35?" micro":""));tile.type="button";tile.dataset.index=index;tile.style.setProperty("--shot-width",width+"px");
    const [status,kind]=statuses[index];
    tile.dataset.status=kind;
    const caption=`镜头 ${index+1}，${framingLabel(s.framing)}，${Number(row.duration.toFixed(2))}秒，${status}`;tile.setAttribute("aria-label",caption);tile.title=caption;
    tile.onclick=event=>{
      const fraction=event.detail?TimelineMath.clamp((event.clientX-tile.getBoundingClientRect().left)/width,0,1):0;
      const time=view==="film"&&!fraction?TimelineMath.shotSeekTime(row):row.start+row.duration*fraction;
      seekTimeline(time).catch(e=>error(e.message));
    };
    const thumb=el("span",undefined,"shot-thumb");if(s.image){const image=el("img");image.src=s.image;image.alt=s.action||s.framing;image.loading="lazy";thumb.append(image);}else{const empty=el("span",undefined,"no-image");empty.append(icon("shots"),el("span","等待画面"));thumb.append(empty);}
    if(s.image&&width>170){
      const context=el("span",undefined,"tile-context");
      context.append(el("strong",framingLabel(s.framing)),el("span",s.action||s.scene_description||""));
      thumb.append(context);
    }
    const meta=el("span",undefined,"shot-meta");meta.append(el("strong",String(index+1).padStart(2,"0")),el("span",Number(row.duration.toFixed(2))+" 秒","tile-duration"),el("span",status.includes(" · ")?"待复看":status,"tile-state"));
    if(kind==="warning"||kind==="fallback"||kind==="stale"){
      const flag=el("span",undefined,"tile-flag");
      flag.append(icon(kind==="stale"?"refresh":"attention"));
      if(width>=70)flag.append(kind==="fallback"?"回退":status);
      thumb.append(flag);
    }
    tile.append(thumb,meta);strip.append(tile);
  }
  if(focused!=null)strip.children[focused]?.focus({preventScroll:true});
  viewport.scrollLeft=anchor*timelineLayout.pixelsPerSecond;updateTimelineCursor();
}
function timelineTime(){return scrubTime??(view==="film"?elapsed:(timelineLayout.items[selected]?.start||0)+elapsed);}
function revealTimelineCursor(){const viewport=$("timeline-scroll"),x=TimelineMath.clamp(timelineTime(),0,timelineLayout.total)*timelineLayout.pixelsPerSecond;if(x<viewport.scrollLeft+12)viewport.scrollLeft=Math.max(0,x-12);else if(x>viewport.scrollLeft+viewport.clientWidth-20)viewport.scrollLeft=x-viewport.clientWidth+35;}
function updateTimelineCursor(){
  const t=TimelineMath.clamp(timelineTime(),0,timelineLayout.total),cursor=$("timeline-cursor"),ruler=$("timeline-ruler"),hit=TimelineMath.locate(timelineLayout.items,t);
  cursor.hidden=!hit;cursor.style.transform=`translateX(${Math.min(Math.max(0,timelineLayout.width-1),t*timelineLayout.pixelsPerSecond)}px)`;
  ruler.setAttribute("aria-valuemax",timelineLayout.total);ruler.setAttribute("aria-valuenow",t.toFixed(2));ruler.setAttribute("aria-valuetext",TimelineMath.format(t,true));ruler.setAttribute("aria-disabled",String(!hit));
  $("timeline-position").textContent=`${TimelineMath.format(t,true)} / ${TimelineMath.format(timelineLayout.total,true)}`;
  const current=view==="film"?hit?.index:selected;
  if(current!==timelineHighlight){timelineHighlight=current;for(const tile of $("shot-strip").querySelectorAll(".shot-tile")){const active=Number(tile.dataset.index)===current;tile.classList.toggle("selected",active);tile.setAttribute("aria-pressed",String(active));}}
  for(const id of ["timeline-in","timeline-out","timeline-scale"])$(id).disabled=!hit;
  if(hit){$("timeline-out").disabled=timelineLayout.pixelsPerSecond<=12;$("timeline-in").disabled=timelineLayout.pixelsPerSecond>=384;}
}
function seekPreview(seconds){
  const video=$("preview-video");elapsed=TimelineMath.clamp(seconds,0,view==="film"?timelineLayout.total:TimelineMath.duration(shot()||{}));
  if(video.dataset.clip&&view!=="images"){
    video.hidden=false;$("preview-image").hidden=true;
    if(video.readyState>=1){video.currentTime=TimelineMath.clamp(elapsed,0,Number.isFinite(video.duration)?video.duration:elapsed);pendingSeek=null;}
    else pendingSeek={src:video.dataset.clip,time:elapsed};
  }
  updateClock();revealTimelineCursor();
}
async function seekTimeline(seconds){
  const hit=TimelineMath.locate(timelineLayout.items,seconds);if(!hit)return;
  const serial=++seekSerial;
  if(view==="film"){
    if(!$("preview-video").dataset.clip){toast("成片尚未生成，请先制作");return;}seekPreview(hit.time);return;
  }
  if(view==="script"){await changeView("storyboard");if(view!=="storyboard")return;}
  if(hit.index!==selected){await selectShot(hit.index,false);if(selected!==hit.index||serial!==seekSerial)return;}
  else if(dirty&&!await saveShot())return;
  seekPreview(hit.offset);
}
function changeTimelineScale(direction){const levels=[12,24,48,96,192,384],current=timelineLayout.pixelsPerSecond;$("timeline-scale").value=String(direction>0?(levels.find(v=>v>current+.01)||384):([...levels].reverse().find(v=>v<current-.01)||12));stripKey="";renderStrip();revealTimelineCursor();}
function updateClock(){let duration=view==="film"?timelineLayout.total:TimelineMath.duration(shot()||{});const video=$("preview-video");if(video.dataset.clip&&Number.isFinite(video.duration))duration=video.duration;$("play-time").textContent=`${TimelineMath.format(elapsed,true)} / ${TimelineMath.format(duration,true)}`;updateTimelineCursor();}
function animatePlayhead(){if(!playing)return;elapsed=$("preview-video").currentTime;updateClock();revealTimelineCursor();previewTimer=requestAnimationFrame(animatePlayhead);}
function stopPlayback(){playing=false;cancelAnimationFrame(previewTimer);previewTimer=null;$("preview-video").pause();$("voice-audio").pause();$("play").querySelector("use").setAttribute("href","#i-play");$("play").setAttribute("aria-label","播放镜头");}
async function togglePlay(){
  if(playing){stopPlayback();return;}
  const video=$("preview-video"),s=shot();
  if(!video.dataset.clip){toast(s?.image?"运镜片段尚未生成，可先查看画面":"请先制作镜头");return;}
  video.hidden=false;$("preview-image").hidden=true;if(video.ended)video.currentTime=0;
  try{await video.play();playing=true;$("play").querySelector("use").setAttribute("href","#i-pause");$("play").setAttribute("aria-label","暂停播放");cancelAnimationFrame(previewTimer);animatePlayhead();}catch(e){if(e.name!=="AbortError")error("视频无法播放，请打开成片或重新制作镜头。");}
}
async function listen(){
  if(dirty){toast("请先保存台词，再制作配音");return;}
  const lines=(shot()?.lines||[]).filter(l=>l.audio);if(!lines.length){toast(shot()?.lines.length?"配音尚未生成，请先制作":"这个镜头没有台词");return;}
  const audio=$("voice-audio");let index=0;audio.src=lines[0].audio;audio.onended=()=>{if(++index<lines.length){audio.src=lines[index].audio;audio.play().catch(()=>error("配音无法播放"));}};
  try{await audio.play();toast("正在试听 "+lines[0].speaker+"的配音");}catch(e){if(e.name!=="AbortError")error("配音无法播放，请在任务详情中检查素材。");}
}
function openRepairBatch(){
  if(!state.repair_batch.shortfall)return openResumePreview();
  showPanel("tasks");
  return openProjectBudget();
}
function pendingTail(){
  return state.recovery_tasks?.find(t=>t.action==="replace-tail");
}
function openTailTask(task){
  if(state.human_reviews?.some(i=>i.shot_id===task.shot_id&&i.redo_stage==="replace_tail"))
    return openHumanReview(task.shot_id);
  return editRejectedTail(task,task.unbound?"prompt":"select");
}
function locateFilmShot(sid){
  const row=timelineLayout.items[state.shots.findIndex(s=>s.shot_id===sid)];
  if(view!=="film"||!row||!row.duration||!state.output)return;
  stopPlayback();seekPreview(TimelineMath.shotSeekTime(row));
}
async function openDeliveryWarning(){
  const task=state.recovery_tasks?.find(t=>t.action==="review-warning");
  const sid=task?.shot_id, project=state.project_id, report=state.director;
  if(!state.output||!state.director_current||!Number.isInteger(report?.dynamic_shots)||
      !report.shot_warnings?.[sid]||!state.shots.some(s=>s.shot_id===sid))
    return openHumanReview(sid,task?.review_id);
  if(view!=="film")await changeView("film");
  if(view!=="film"||state.project_id!==project)return;
  const group=[...$("film-warnings").querySelectorAll(".shot-warning")].find(section=>section.dataset.shotId===sid);
  if(!group)return;
  group.focus({preventScroll:true});group.scrollIntoView({block:"center"});
  locateFilmShot(sid);
}
function updateCostJump(){
  const jump=$("cost-jump"),panel=$("film-inspector"),cost=$("production-cost");
  if(jump.hidden||panel.hidden||cost.hidden)return;
  const back=panel.scrollTop>0&&(panel.scrollTop+panel.clientHeight>=panel.scrollHeight-1||
    cost.getBoundingClientRect().top<=panel.getBoundingClientRect().top+10);
  if(jump.dataset.return===String(back))return;
  jump.dataset.return=String(back);
  jump.firstChild.textContent=back?"返回交付":"费用明细";
  jump.setAttribute("aria-controls",back?"film-message":"production-cost");
}
function deliveryFact(label,value,tone="",target=null){
  const row=el(target?"button":"div",undefined,"delivery-row");
  if(target){
    row.setAttribute("aria-controls",target.id);
    row.title="查看待复看镜头";
    row.onclick=()=>{target.focus({preventScroll:true});target.scrollIntoView({block:"start"});};
  }
  row.append(el("span",label),el("strong",value,tone));
  return row;
}
let deliveryKey="";
function renderDelivery(report,original,notices,needsCheck){
  const entries=Object.entries(report.shot_warnings||{});
  const audit=report.delivery_audit, fallback=report.fallback_shots||[];
  const summary=$("film-message");
  summary.textContent=original+"已导出";
  if(!report.dynamic_shots&&fallback.length)summary.textContent+=" · 仅完成关键帧运镜，未取得可用动态视频";
  const blocked=state.busy||requestBusy||formDirty||checkingCloud;
  // Preserve keyboard focus and the inspector's scroll position across status polls.
  const key=JSON.stringify([state.project_id,state.output,state.hd_output,original,entries,fallback,
    report.dynamic_shots,report.hd_warnings,report.enhanced_shots,audit?.status,audit?.timeline?.status,
    audit?.lip_sync,blocked,needsCheck,state.shots.map(s=>[s.shot_id,s.workflow_kind])]);
  if(key===deliveryKey)return;
  const facts=$("delivery-facts");
  facts.replaceChildren(
    deliveryFact("动态镜头",`${report.dynamic_shots} / ${state.shots.length} 镜`),
    deliveryFact("静态回退",fallback.length+" 镜",fallback.length?"caution":""),
    deliveryFact("待人工复看",entries.length+" 镜",entries.length?"caution":"",entries.length?notices:null)
  );
  const passed=[];
  if(audit?.status==="technical_passed")passed.push("技术检查通过");
  if(audit?.timeline?.status==="passed")passed.push("时间线检查通过");
  if(passed.length){
    const line=el("p",undefined,"delivery-check");
    line.append(icon("ok"),passed.join(" · "));facts.append(line);
  }
  if(audit?.lip_sync==="not_checked"){
    const line=el("p",undefined,"delivery-check unverified");
    line.append(icon("attention"),"精确口型未验证");facts.append(line);
  }
  notices.replaceChildren();
  if(entries.length){
    notices.append(el("h3","待复看镜头"));
    if(needsCheck){
      const check=button(checkingCloud?"检查中…":"检查云端环境",checkCloudHere,"check-link");
      check.disabled=blocked;
      notices.append(check);
    }
  }
  for(const [sid,issues] of entries){
    const index=state.shots.findIndex(item=>item.shot_id===sid);
    const group=el("section",undefined,"shot-warning");
    const title=index<0?sid:`第 ${index+1} 镜`;
    group.dataset.shotId=sid;group.tabIndex=-1;group.setAttribute("aria-label",title+" · 待复看");
    const heading=el("strong",title);
    if(fallback.includes(sid))heading.append(el("span","静态回退"));
    group.append(heading,el("p",Object.values(issues).map(warningText).join(" "),"detail-note"));
    notices.append(group);
    if(index<0)continue;
    const fixImage=issues.image||issues.identity||issues.outfit||issues.video?.origin==="first_frame"||state.shots[index].workflow_kind==="text_to_image";
    const locate=button("定位镜头",()=>locateFilmShot(sid));
    const redo=button(fixImage?"重画关键帧":"重做视频",()=>start(fixImage?"regenerate":"regenerate-video",{shot_id:sid}));
    redo.disabled=blocked;
    if(needsCheck)redo.title="先检查云端环境，确认费用后才会提交";
    for(const control of [locate,redo])control.setAttribute("aria-label",title+" · "+control.textContent);
    const actions=el("div",undefined,"action-pair");
    actions.append(locate,redo);group.append(actions);
  }
  const cloud=state.project?.production_mode==="cloud";
  if(state.hd_output&&!cloud)notices.append(el("p",`高清版已增强 ${report.enhanced_shots?.length||0} 镜`));
  for(const [sid,message] of Object.entries(report.hd_warnings||{})){
    if(cloud&&sid==="film")continue;
    notices.append(el("p",`${sid==="film"?"高清版":sid} 未增强，保留原片。 ${message}`,"detail-note"));
  }
  deliveryKey=key;
}
function render() {
  if(!state)return;
  selected=Math.min(selected,Math.max(0,state.shots.length-1));
  let progressText=state.shots.length?`${state.phase} · 画面 ${state.image_count}/${state.shots.length} · 配音 ${state.voice_count}/${state.voice_total}`:state.phase;
  if(state.project?.audio_mode==="native_locked"&&state.shots.length){
    const speakers=state.characters.filter(c=>c.needs_sample);
    progressText=state.phase+" · 画面 "+state.image_count+"/"+state.shots.length+
      (speakers.length?" · 样音 "+speakers.filter(c=>c.voice_sample).length+"/"+speakers.length:" · 原生环境音");
  }
  if(state.director_current&&state.director?.result_state==="delivered_with_defects"){
    const count=Object.keys(state.director.shot_warnings||{}).length;
    progressText+=count?` · ${state.shots.length} 镜中 ${count} 镜待复看`:" · 有镜头待复看";
  }
  const progress=state.director_current&&state.director?.shot_progress;
  const humanItems=state.human_reviews||[],humanPassed=new Set(humanItems.filter(v=>v.status==="passed"&&!humanItems.some(x=>x.shot_id===v.shot_id&&x.status!=="passed")).map(v=>v.shot_id));
  if(progress)progressText+=` · 镜头阶段完成 ${progress.ready.length}/${progress.total} · 待处理 ${progress.pending.filter(id=>!humanPassed.has(id)).length}`+(humanPassed.size?` · 人工通过 ${humanPassed.size}`:"");
  const primary=state.recovery_tasks?.find(t=>t.action===state.next_action)||state.recovery_tasks?.[0];
  const partial=Boolean(primary||humanItems.length||(state.director_current&&["running","needs_review"].includes(state.director?.result_state)&&state.director?.remaining_problems?.length));
  $("review-notice").hidden=!partial||view==="review";
  document.body.classList.toggle("review-pending",partial&&view!=="review");
  let summary=primary?.message||"独立工作已保存，待审镜头可逐项处理。";
  let label="查看处理方式";
  if(state.busy)summary="有镜头待处理，其他独立镜头继续制作。";
  else if(state.next_action==="confirm-edits")label="核对新版分镜";
  else if(state.next_action==="replace-tail")label="处理尾帧";
  else if(state.next_action==="human-review")label="审核待审镜头";
  else if(state.repair_batch&&["episode-budget","resume-preview"].includes(state.next_action)){
    const b=state.repair_batch;
    summary=b.pending.length+" 镜待自动返工，原片暂未通过。"+(b.shortfall?"还缺 "+b.shortfall+" 个任务名额。":"将重新合成并逐镜复审。");
    label=b.shortfall?"核对本集额度":"预览并继续返工";
  }else if(state.next_action==="resume-preview"){
    const queued=humanItems.filter(v=>v.status==="rejected").length;
    summary=queued?`${queued} 个镜头待重做，继续前请核对本批任务。`:"人工通过已保存，继续前请核对本批任务。";
    label="查看人工审核";
  }else if(state.next_action==="resume-original")label="查看回执";
  else if(primary?.action==="review-warning"){
    summary=deliveryNotice(primary,state.shots,state.recovery_tasks);
    label="查看待复看镜头";
  }
  else if(primary)label=({"casting":"核对角色候选","resolve-references":"核对分镜引用","listening-review":"进入成片听审","episode-budget":"查看预算缺口"})[primary.action]||label;
  $("show-pending").dataset.action=primary?.action||"";
  $("review-summary").textContent=summary;
  $("review-summary").title=primary?.action==="review-warning"&&!state.busy?primary.message||summary:summary;
  $("show-pending").textContent=label;
  $("show-review").textContent=state.repair_batch?"查看返工前原片":"查看整集审片预览";
  $("show-review").hidden=!state.review_preview?.url&&!state.repair_batch;
  $("busy-bar").hidden=!state.busy;$("stop").disabled=!state.busy;$("pause").disabled=!state.busy;
  $("import").disabled=state.busy||requestBusy;
  fillInspector();
  updateShotActions();
  updateRouteNote();
  renderQuality();
  renderVideoQuality();renderUpscale();renderEditorial();
  $("redo").disabled=state.busy||!shot()||view==="script";$("listen").disabled=!shot()?.lines.some(l=>l.audio)||dirty||view==="script";
  $("redo-video").disabled=state.busy||requestBusy||!shot()||shot()?.workflow_kind==="text_to_image";
  $("upload-end-frame").disabled=state.busy||requestBusy||!shot();
  $("previous").disabled=selected===0||view==="film";$("next").disabled=selected>=state.shots.length-1||view==="film";
  $("play").disabled=!((view==="film"?filmSource():shot()?.clip)&&view!=="images");
  for(const input of document.querySelectorAll(".inspector input,.inspector select,.inspector textarea"))input.disabled=(state.busy&&state.production_strategy==="manual")||!shot()||view==="script";
  if(state.newer_draft_pending&&!dirty)$("edit-note").textContent="新版本已保存 · 当前任务继续使用执行快照";
  for(const select of $("shot-cast-bindings").querySelectorAll("select")){const present=[...$("shot-cast-bindings").querySelectorAll("input[data-cast]")].find(i=>i.dataset.cast===select.dataset.character);if(!present?.checked)select.disabled=true;}
  if(state.character_lock_enabled&&shot()?.characters.length){$("image-route").disabled=true;for(const input of $("image-ref-bindings").querySelectorAll("input,select")){const item=libraryItem(input.dataset.ref||input.dataset.target);if(item&&["character","outfit"].includes(item.kind))input.disabled=true;}}
  for(const input of document.querySelectorAll(".script-view input,.script-view select,.script-view textarea"))input.disabled=state.busy||requestBusy;
  $("story-hd").disabled=state.busy||requestBusy||$("story-static").checked||$("story-strategy").value==="manual";
  const draft=form();
  renderGeneration(draft);
  updateDraftSummary(draft,progressText);
  const toCheck=state.cloud_available&&needsCloudCheck()&&view!=="script";
  const canCheckHere=toCheck&&["storyboard","images","film","characters","voice"].includes(view);
  const inPlace=canCheckHere&&!cloudCheck&&(dirty||!!cloudCheckKey(draft));
  const connection=$("connection");
  connection.disabled=checkingCloud;
  connection.title=inPlace?"点击核对百炼环境和模型权限，不提交制作":toCheck?"去剧本页查看检查详情或保存项目":"打开设置";
  connection.onclick=inPlace?checkCloudHere:toCheck&&view==="settings"?checkSettingsEnvironment:()=>showPanel(toCheck?"script":"settings");
  if(toCheck){
    const link=connection.querySelector("span");
    if(cloudCheck)link.textContent="查看检查详情";
    else if(inPlace&&["characters","voice"].includes(view))link.textContent="检查云端环境";
    else if(!inPlace&&view!=="settings")link.textContent="去剧本页检查";
    if(checkingCloud)link.textContent="检查中…";
  }
  $("check-for-redo").hidden=!toCheck||!shot()||dirty||view==="film";
  $("check-for-redo").disabled=checkingCloud||requestBusy;
  $("check-for-redo").textContent=checkingCloud?"检查中…":"检查云端环境";
  renderGallery();
  $("make").hidden=view==="script"||(view==="images"&&!$("continue-gallery").disabled)||view==="projects"||(view==="film"&&!!state.output);
  if(toCheck&&(checkingCloud||requestBusy||dirty||formDirty))$("redo").disabled=$("redo-video").disabled=true;
  if(state.error&&state.error!==dismissedError)error(state.error);
  else if(!state.error)$("error-banner").hidden=true;
  renderStrip();updatePreview();
  const film=view==="film";document.querySelector(".inspector-body").hidden=film;document.querySelector(".inspector-actions").hidden=film;$("film-inspector").hidden=!film;
  if(film)renderProductionCost();
  $("cost-jump").hidden=!film||!state.production_cost;
  document.querySelector(".inspector-heading h2").textContent=film?(isReviewFilm()?"审片与待处理":"成片交付"):"镜头设置";$("shot-count").hidden=film;
  $("film-message").textContent=state.output?`${state.shots.length} 个镜头 · ${state.form.aspect} · MP4 已导出`:"制作完成后，可在这里播放和打开成片。";
  const delivered=state.output&&state.director_current?state.director:null;
  const notices=$("film-warnings");
  if(film&&$("film-inspector").dataset.project!==(state.project_id||"")){
    $("film-inspector").dataset.project=state.project_id||"";
    $("film-inspector").scrollTop=0;
  }
  const measured=Number.isInteger(delivered?.dynamic_shots);
  if(film&&state.output){
    const pending=Object.keys(delivered?.shot_warnings||{}).length;
    const defects=delivered?.result_state==="delivered_with_defects";
    $("shot-state").dataset.warning=String(defects||pending>0);
    $("shot-state").textContent=pending?`已导出 · ${pending} 镜待复看`:defects?"已导出 · 有已披露缺陷":"成片已导出";
  }else $("shot-state").dataset.warning="false";
  if(!measured){
    notices.replaceChildren();
    deliveryKey="";
  }
  const cloud=state.project?.production_mode==="cloud", original=cloud?"原版":"直出版";
  const enlarging=cloud&&state.busy&&state.phase?.includes("本地放大");
  $("open-direct-label").textContent="打开"+original;
  $("enhance").textContent=enlarging?"本地放大中…":cloud?"本地放大":"高清精修";
  $("enhance").hidden=cloud?!delivered||!state.current_form||!!state.hd_output:!delivered?.dynamic_shots;
  $("enhance").disabled=state.busy||requestBusy||formDirty||cloud&&!canEnhanceCloud();
  $("local-hd-note").hidden=cloud||!delivered;
  $("cloud-hd-note").hidden=!cloud||!delivered||!state.current_form;
  const scale=state.settings.upscale?.multiplier, hdWarning=delivered?.hd_warnings?.film;
  $("cloud-hd-note").textContent=enlarging?state.phase:state.hd_output?
    "原版 "+(state.direct_size?.join("×")||"")+" 和高清版 "+(state.hd_size?.join("×")||"")+" 已分开保存。":
    hdWarning?hdWarning+" 调整后可点击「本地放大」重试。":
    "点击后用本机 ComfyUI 放大"+(scale?" "+scale+" 倍":"")+"，另存高清版。原版保留，不调用百炼。";
  $("play-hd").hidden=!state.hd_output;
  $("play-hd").textContent=hdPreview&&hdPreview===state.hd_output?"切回"+original:"播放高清版";
  $("play-hd").onclick=()=>{hdPreview=hdPreview===state.hd_output?"":state.hd_output;render();};
  $("hd-output").hidden=!state.hd_output;
  $("hd-output").href=state.hd_output||"";
  $("film-inspector").classList.toggle("has-report",!!measured);
  $("delivery-facts").hidden=!measured;
  if(measured){
    renderDelivery(delivered,original,notices,toCheck);
  }
  $("open-output").disabled=$("open-folder").disabled=!state.output;
  $("open-review").hidden=!state.review_preview?.url;
  $("open-output").hidden=$("open-folder").hidden=isReviewFilm();
  if(isReviewFilm())$("film-message").textContent=`${state.review_preview.ready}/${state.review_preview.total} 个片段就绪；待审候选与占位均已标记。预览保留镜头顺序与时长，尚未正式采用。`;
  $("film-pending").replaceChildren();
  if(film&&(state.director_current||humanItems.length))renderPendingQueue($("film-pending"),state.director);
  if(film)updateCostJump();
  if(panelType==="tasks"&&$("panel").open)renderTasks();
  renderSection();
}
async function refresh() {
  const next=await api(libraryMode&&view==="characters"?"state?library=1":"state");
  const first=!state;
  if(state?.project_id!==next.project_id){
    libraryMode=false;librarySelected="";sectionCharacter="";
    $("timeline-scale").value="auto";
    $("timeline-scroll").scrollLeft=0;
    lastStage=next.shots.length?"storyboard":"script";
  }
  const done=state?.busy&&!next.busy;state=next;
  if(first){loadForm(next.form);selected=next.selected;if(!next.shots.length)view="script";}
  if(done&&next.phase==="角色定妆待确认"){
    libraryMode=false;view="characters";sectionCharacter=next.casting_tasks?.[0]?.character_id||"";
  }else if(done&&next.phase==="整集关键帧待确认")view="images";
  render();applyView();
  document.body.classList.remove("loading");
}
let lastStage="storyboard";
function applyView() {
  const section=sectionViews.includes(view);
  if(!section)lastStage=view;
  $("make").className=section?"secondary":"primary";
  $("director-view").classList.toggle("film-view",view==="film");
  const script=view==="script", emptyScript=script&&!state.shots.length;
  $("script-view").hidden=$("script-inspector").hidden=!script;$("director-view").hidden=script||view==="images"||section;$("keyframe-gallery").hidden=view!=="images";$("section-view").hidden=!section;$("section-inspector").hidden=!section;$("inspector").hidden=section||script;document.querySelector(".filmstrip").hidden=section||emptyScript;
  document.querySelector(".workspace").classList.toggle("empty-script",emptyScript);
  document.querySelector(".workspace").classList.toggle("script-mode",view==="script");document.querySelector(".workspace").classList.toggle("section-mode",section);
  const warnings=state.director_current&&Object.keys(state.director?.shot_warnings||{}).length;
  const info={
    script:$("story-text").value.trim()?"已填写":"",
    storyboard:state.shots.length?state.shots.length+" 镜":"",
    images:state.shots.length&&state.image_count?`${state.image_count}/${state.shots.length} 镜已有画面`:"",
    film:state.output?(warnings?warnings+" 镜待复看":"已导出"):isReviewFilm()?"有审片预览":""
  };
  for(const b of document.querySelectorAll(".workflow [data-view]")){
    const note=info[b.dataset.view];
    b.title=b.textContent+(note?" · "+note:"");
    b.setAttribute("aria-label",b.title);
    b.classList.toggle("has-content",!!note);
    b.classList.toggle("attention",b.dataset.view==="film"&&!!state.output&&!!warnings);
    const active=b.dataset.view===view;
    b.classList.toggle("active",active);
    if(active)b.setAttribute("aria-current","step");else b.removeAttribute("aria-current");
  }
  for(const b of document.querySelectorAll(".rail button")){const active=b.dataset.panel?b.dataset.panel===view:["storyboard","images","film","script"].includes(view);b.classList.toggle("active",active);if(active)b.setAttribute("aria-current","page");else b.removeAttribute("aria-current");}fitFrame();renderStrip();
}
async function changeView(next){
  if(savingShot||dirty&&!await saveShot())return;
  const changed=next!==view;
  if(next!=="characters")libraryMode=false;
  view=next;previewKey="";stopPlayback();
  for(const media of document.querySelectorAll("#section-body audio,#section-body video"))media.pause();
  applyView();render();
  if(changed&&(view==="images"||view==="storyboard"))document.querySelector(".inspector-body").scrollTop=0;
  if(changed&&view==="images")$("keyframe-grid").querySelector('[aria-current="true"]')?.scrollIntoView({block:"nearest"});
  if(view==="script")$("story-text").focus();
}
async function start(action="make", extra={}, stay=false){
  if(state.busy||requestBusy||checkingCloud||savingShot||$("cloud-confirm").open)return;
  if(["make","plan"].includes(action)&&scriptProblem(form()))return toast(scriptProblem(form()));
  if(requiresLocalCopy())return toast($("cloud-note").textContent);
  const retake=$("story-cloud").checked&&["regenerate","regenerate-video","regenerate-voice"].includes(action);
  if(retake&&["reconcile-job","resume-original"].includes(state.next_action))return showPanel("tasks");
  if(dirty&&!await saveShot())return;
  if(state.next_action==="confirm-edits"&&state.current_form&&!formDirty)return openEditedReview();
  if(action==="make"&&state.current_form&&!formDirty){
    switch(state.next_action){
      case "reconcile-job":
      case "retry-plan": return showPanel("tasks");
      case "resolve-references": return openReferenceReview();
      case "casting": libraryMode=false;sectionCharacter=state.casting_tasks?.[0]?.character_id||"";return changeView("characters");
      case "replace-tail": return openTailTask(pendingTail());
      case "human-review": return openHumanReview();
      case "episode-budget": return openRepairBatch();
      case "resume-preview": return openResumePreview();
      case "resume-original": action="resume-original";break;
    }
  }
  const localHd=action==="enhance"&&state.project?.production_mode==="cloud"?{project_id:state.project_id,output:state.output}:null;
  if(retake&&needsCloudCheck()){
    const target=extra.line_id?sectionLine:shot()?.shot_id;
    if(!await checkCloudHere()||state.busy||requestBusy||target!==(extra.line_id?sectionLine:shot()?.shot_id))return;
  }
  if(!localHd&&generationForm().production_mode==="cloud"&&$("make").disabled)
    return toast(view==="script"?$("cloud-note").textContent:"请回到剧本页保存项目并检查云端环境。");
  clearTimeout(draftTimer);requestBusy=true;render();
  await draftRequest.catch(()=>{});
  const payload=localHd||(action==="resume-original"?{project_id:state.project_id,scope:state.receipt_scope,retry_failed:!!extra.retry_failed}:{form:form(),...extra});
  const ok=await perform(action,payload);requestBusy=false;render();
  if(ok){formDirty=false;dismissedError="";if(!stay)await changeView("storyboard");}
}
function closePanel(){$("panel").close();panelType="";}
function showPanel(type){
  if(type!=="tasks"){changeView(type).catch(e=>error(e.message));return;}
  panelType="tasks";$("panel-title").textContent="任务详情";renderTasks();
  if(!$("panel").open)$("panel").showModal();
}
function renderAuditStatus(body,d){
  const group=el("section",undefined,"director-status");group.append(el("h3","检查覆盖与交付"));
  const results={delivered:"已交付",delivered_with_defects:"已交付 · 有已披露缺陷",blocked:"待处理 · 未采用",needs_confirmation:"定妆待处理",needs_review:"独立工作已保存 · 有镜头待审 · 未正式采用",paused:"已暂停",running:"制作中",keyframes_complete:"关键帧检查完成"};
  const disclosure=d.delivery_audit?.disclosure;
  if(disclosure?.shot_count)group.append(el("p",`待复看 ${disclosure.shot_count} 镜，共 ${disclosure.items.length} 项。关键缺陷 ${disclosure.severity_counts.critical||0} 项，未核实 ${disclosure.severity_counts.unverified||0} 项，轻微缺陷 ${disclosure.severity_counts.minor||0} 项。`,"notice"));
  group.append(el("p",`结果：${results[d.result_state]||d.result_state||"准备中"}。采样检查仅说明已看过的画面，不能保证全帧一致。`));
  for(const [sid,warnings] of Object.entries(d.prompt_warnings||{}))
    group.append(el("p",sid+" · "+warnings.join(" "),"muted"));
  const labels={match:"符合基准",mismatch:"与基准不符",uncertain:"无法判断",not_applicable:"本阶段无需比较"};
  for(const [shotId,stages] of Object.entries(d.review_coverage||{})){
    const details=el("details",undefined,"inline-report");details.append(el("summary",`${shotId} · 查看逐人证据与采样范围`));
    for(const [stage,item] of Object.entries(stages)){
      const c=item.coverage||{},points=c.points||[];details.append(el("h4",stage==="clip"?"裁剪后画面":directorStages[stage]||stage),el("p",`${qualityLabels[item.status]||item.status} · ${c.scope==="single_image"?"单张图片":`${points.length}个采样时刻 / ${Number(c.duration||0).toFixed(2)}秒`} · 全帧检查未执行`));
      if(d.human_resolutions?.[shotId]?.[stage])details.append(el("p","人工已通过当前版本；以下模型原结论保留，未改写为自动通过。","quality-note"));
      for(const subject of item.objects?.subjects||[]){const name=state.characters.find(p=>p.character_id===subject.character_id)?.name||subject.character_id;details.append(el("p",`${name}：身份${labels[subject.identity]}，服装${labels[subject.state]}。${subject.evidence}`),el("p",`覆盖帧 ${subject.frame_indices.join("、")}；未记录观察的帧 ${(subject.unobserved_frame_indices||[]).join("、")||"无"}。`,"muted"));}
      if(c.uncovered_requested_intervals?.length)details.append(el("p","部分风险区间达到采样容量，尚未覆盖；查看任务证据了解范围。","notice"));
    }
    group.append(details);
  }
  if(d.delivery_audit)group.append(el("p",`成片技术检查：${({technical_passed:"通过",failed:"失败",needs_review:"有黑帧区间需核对剧情"})[d.delivery_audit.status]||d.delivery_audit.status}；镜头顺序仅核对首帧与中间帧。`));
  const speech=d.speech_audit;
  const reasons={model_not_configured:"未配置语音识别",no_external_dialogue:"没有外部配音",
    no_recognition_budget:"未授权语音识别次数",project_recognition_cap_reached:"识别次数已用完，音频待核验",
    submission_unknown:"识别请求结果未知，需先对账",unresolved_prior_review:"上次听审问题仍未解决",
    simulation_provider_not_configured:"模拟环境没有识别回执"};
  const audioStatus=reasons[speech?.reason]||({matched:"识别文本与时间线匹配，尚未独立听审",needs_review:"发现待听审内容"})[speech?.status]||"未检查";
  if(d.native_speech){
    const checks=Object.values(d.native_speech),matched=checks.filter(x=>x.status==="matched").length;
    group.append(el("p",`对白镜头共 ${checks.length} 镜，识别与原文一致 ${matched} 镜。请在配音页核对，口型同步未检查。`,"muted"));
  }else group.append(el("p",`音频内容 · ${audioStatus}。口型同步未检查。`,speech?.status==="needs_review"?"notice":"muted"));
  if(d.validation_budget){const b=d.validation_budget;group.append(el("h4","本轮隔离验收预算"),el("p",`云端尝试 ${b.cloud_request_attempts}/${b.limits.cloud_calls} · 图片 ${b.reserved.image_tasks}/${b.limits.image_tasks} · 视频 ${b.reserved.video_tasks}/${b.limits.video_tasks} · 放大 ${b.reserved.upscale_tasks}/${b.limits.upscale_tasks}`),el("p",`GPU占用 ${Math.ceil(b.reserved.gpu_seconds)}/${b.limits.gpu_seconds}秒；包含失败与未知提交，重启不清零。`,"muted"));}
  body.append(group);
}
function renderDirectorProblem(body,d){
  // A failure before casting has no per-shot remaining_problems or decision.
  if(d.result_state!=="blocked"||!d.last_problem)return;
  const p=d.last_problem,capability=["capability_route_unverified","capability_profile_unverified"].includes(p.code);
  const block=el("section",undefined,"director-status");
  block.append(el("h3",capability?"旧版前置限制已取消":"当前阻塞原因"));
  if(capability){
    const labels={reference:"Qwen 参考生成",text:"文生图",upscale:"视频放大"};
    const route=p.objects?.[0],name=labels[route]||route||"当前生成路线";
    block.append(el("p",`${name}可以直接在当前项目中生成、审片和有限返工，无需先建隔离副本。点击下方“继续制作”恢复，调用和失败尝试继续计入原项目预算。`));
    const ready=p.evidence?.route_readiness,summary=state.routes?.[route]?.evidence;
    if(ready){
      block.append(el("p",`历史记录：${ready.records} 条，完整验收 ${ready.eligible_records} 条。这些记录用于说明已有验证范围，不再作为生成前置条件。`));
      const gaps={artifact_changed_or_missing:"结果或回执文件缺失、已改变",environment_not_recorded:"未记录执行时环境",environment_changed:"执行环境已变化",execution_evidence_incomplete:"真实执行证据不完整",input_mapping_not_verified:"参考输入映射未验证",technical_not_passed:"技术检查未通过",independent_content_not_passed:"缺少独立内容验收"};
      const missing=[...new Set((ready.record_gaps||[]).flatMap(r=>r.missing||[]))];
      if(missing.length)block.append(el("p","已有记录的缺项："+missing.map(k=>gaps[k]||k).join("；")+"。"));
    }else if(summary){
      block.append(el("p",`已登记 ${summary.records} 条历史记录，独立内容通过 ${summary.independent_content_passed} 条；当前环境及具体参数仍需核对。`));
    }
    block.append(el("p","仍会检查模型与工作流是否可用、参考图是否绑定正确、输入容量和预算。生成完成后，人物、服装等质量检查通过才会采用；缺少历史记录不会被冒充为已验收。","muted"));
  }else block.append(el("p",p.message||"制作已暂停，请检查保留的执行记录。"));
  const evidence=el("details",undefined,"inline-report");evidence.append(el("summary","查看保留的阻塞记录"),el("pre",JSON.stringify(p,null,2),"report-view"));block.append(evidence);body.append(block);
}
function warningLabel(severity){
  return {critical:"关键缺陷",minor:"轻微缺陷",unverified:"未核实"}[severity]||"待复看";
}
function deliveryNotice(primary,shots,tasks){
  const index=shots.findIndex(s=>s.shot_id===primary.shot_id);
  const pending=new Set(tasks.filter(t=>t.action==="review-warning"&&t.shot_id).map(t=>t.shot_id));
  return [
    index>=0?`第 ${index+1} 镜`:"成片",
    directorStages[primary.stage],
    warningLabel(primary.severity),
    pending.size>1?`共 ${pending.size} 镜待复看`:""
  ].filter(Boolean).join(" · ");
}
function warningText(item){
  if(typeof item==="string")return item;
  return warningLabel(item.severity)+" · "+item.summary;
}
function renderPendingQueue(body,d){
  const problems=(d.remaining_problems||[]).filter(p=>p.category!=="delivery_warning");
  if(!problems.length)return;
  body.append(el("h3","待处理镜头"),el("p","独立镜头继续执行；恢复制作会复用有效素材。人物争议保留原检查结论，预览不代表正式采用。","muted"));
  const firstReview=state.recovery_tasks?.some(t=>t.action==="human-review")
    &&state.human_reviews.find(i=>i.can_decide&&i.status==="pending");
  for(const s of state.shots||[]){
    const issues=problems.filter(p=>(p.objects||[]).includes(s.shot_id));
    if(!issues.length)continue;
    const row=el("div",undefined,"pending-shot");
    const reviews=(state.human_reviews||[]).filter(v=>v.shot_id===s.shot_id);
    const status=reviews.some(v=>v.status==="rejected"&&v.redo_stage==="replace_tail")?"待更换尾帧":reviews.some(v=>v.status==="rejected")?"已排入重做":reviews.length&&reviews.every(v=>v.status==="passed")?"人工已通过":"待处理";
    row.append(el("h4",`镜头 ${String(s.index).padStart(2,"0")} · ${status}`));
    if(state.repair_batch)row.append(el("p","等待本批自动返工。可查看原片和争议依据。"));
    else for(const p of issues)row.append(el("p",p.message));
    if(!reviews.some(i=>i.can_decide||i.status!=="pending"))
      row.append(el("p","当前无法审核此镜头，请查看任务详情中的处理方式。","muted"));
    else if(s.shot_id!==firstReview?.shot_id&&!state.recovery_tasks?.some(t=>t.action==="replace-tail"&&t.shot_id===s.shot_id))
      row.append(button(state.repair_batch?"查看返工前原片":status==="待处理"?"审核此镜头":"查看审核记录",async()=>{closePanel();await openHumanReview(s.shot_id);}));
    body.append(row);
  }
  if(state.review_preview?.url)body.append(button("查看整集审片预览",async()=>{closePanel();await changeView("film");}));
  if(d.review_preview_problem)body.append(el("p","预览暂未导出："+d.review_preview_problem.message+"。已完成镜头仍保留，可在修复后继续制作。","notice"));
}
function renderRepairSummary(body,d,batch){
  const r=d.repair_summary,m=d.manual_decisions||{},estimate=d.job_estimate;
  if(!r&&!m.pass&&!m.reject&&!estimate)return;
  const group=el("section",undefined,"director-status");
  group.append(el("h3","返工与复审"));
  if(batch){
    group.append(el("p","计入本批返工和复审，预计共 "+batch.estimated_jobs+" 项，当前上限 "+batch.max_jobs+" 项。"));
  }else if(estimate){
    const pending=estimate.generation_tasks!=null&&estimate.visual_reviews!=null?`预检时预计新增 ${estimate.generation_tasks} 次生成、${estimate.visual_reviews} 次视觉检查。`:"";
    group.append(el("p",`本版基础任务预计 ${estimate.estimated_jobs} / ${estimate.max_jobs}，另计补审和返工。${pending}`,"muted"));
  }
  if(r?.attempts){
    const waiting=(r.outcomes?.awaiting_review||0)+(r.outcomes?.generating||0);
    const incomplete=(r.outcomes?.review_incomplete||0)+(r.outcomes?.submission_unknown||0)+(r.outcomes?.generation_failed||0)+(r.outcomes?.not_submitted||0);
    const checked=r.attempts-waiting-incomplete;
    const result=checked?`复审通过 ${r.passed_recheck} / ${checked} （${Math.round(100*r.passed_recheck/checked)}%）`:"尚无复审结果";
    const adopted=Number.isInteger(r.adopted)?`，采用 ${r.adopted} 次`:"";
    group.append(el("p",`本轮自动返工 ${r.attempts} 次，${result}${adopted}，待复审 ${waiting} 次`+
      (incomplete?`，生成或复审未完成 ${incomplete} 次。`:"。")));
    const reasons={missing_subject:"人物缺失",extra_subject:"多余人物",identity_mismatch:"人物身份",wrong_state:"服装或状态",wrong_scene_prop:"场景或道具",motion_drift:"动作漂移",distortion:"画面畸变",prompt_conflict:"提示词冲突",unclear:"证据不足",other:"其他"};
    const counts=Object.entries(r.cause_counts||{}).map(([code,n])=>(reasons[code]||code)+" "+n);
    if(counts.length)group.append(el("p","返工涉及 "+counts.join(" · "),"muted"));
    const changes=Object.values(d.repair_attempts||{}).filter(a=>a.newly_reported?.length||a.candidate_issues?.length||a.remaining?.length||a.reappeared?.length);
    if(changes.length){
      const details=el("details",undefined,"inline-report");
      details.append(el("summary","查看本轮复审问题"));
      for(const a of changes){
        const labels=issues=>issues.map(key=>reasons[key.split("/")[0]]||key).join("、");
        const parts=[a.shot_id];
        if(a.remaining?.length)parts.push("仍有"+labels(a.remaining));
        if(a.reappeared?.length)parts.push("后续检查再次发现"+labels(a.reappeared));
        if(a.newly_reported?.length)parts.push("新发现"+labels(a.newly_reported));
        if(a.candidate_issues?.length)parts.push("候选未通过"+labels(a.candidate_issues));
        details.append(el("p",parts.join(" · ")));
      }
      group.append(details);
    }
  }
  group.append(el("p",`项目累计人工决定 ${(m.pass||0)+(m.reject||0)} 项，包含通过 ${m.pass||0} 项，退回 ${m.reject||0} 项。`,"muted"));
  body.append(group);
}
const budgetLabels={max_jobs:"本版任务数",max_model_calls:"项目模型调用",max_gpu_tasks:"项目 GPU 任务"};
function budgetGaps(report,increases={}){
  const {estimate:e,budget:b}=report;
  const gaps={max_jobs:e.shortfall,max_model_calls:e.model_shortfall,max_gpu_tasks:e.gpu_shortfall};
  const remaining=Object.entries(gaps).map(([key,gap])=>[key,gap-(increases[key]||0)]).filter(([,n])=>n>0);
  const items=remaining.map(([key,n])=>budgetLabels[key]+"缺 "+n);
  if(e.tts_shortfall)items.push("配音字数缺 "+e.tts_shortfall);
  if(e.minimum_seconds>e.seconds_limit)items.push("时间线超过时长上限");
  return items;
}
function budgetFacts(report){
  const {estimate:e,budget:b}=report;
  const rows=[
    ["版本任务",e.estimated_jobs,e.max_jobs,e.shortfall],
    ["新增模型调用",e.model_calls,e.remaining.model,e.model_shortfall],
    ["新增 GPU 任务",e.gpu_tasks,e.remaining.gpu,e.gpu_shortfall],
    ["本轮配音字数",e.tts_characters+e.tts_used,e.tts_limit,e.tts_shortfall]
  ];
  const section=el("section",undefined,"director-status");
  section.append(el("h3","本集制作预检"));
  const gaps=budgetGaps(report);
  if(gaps.length)section.append(el("p","当前缺口 · "+gaps.join("，"),"notice"));
  const table=el("table",undefined,"task-table"),head=el("tr");
  for(const title of ["项目","预计需求","可用额度","缺口"])head.append(el("th",title));
  table.append(head);
  for(const [label,count,limit,gap] of rows){
    const tr=el("tr");
    tr.append(el("td",label),el("td",String(count)),el("td",String(limit)),el("td",gap?String(gap):"—",gap?"notice":""));
    table.append(tr);
  }
  const m=e.model_breakdown;
  if(Number.isFinite(e.minimum_seconds))
    section.append(el("p",`时间线至少 ${e.minimum_seconds.toFixed(2)} / ${e.seconds_limit} 秒，已计入可复用配音和帧网格。待生成对白按实际时长复核。`));
  if(e.tts_unknown?.length)
    section.append(el("p","配音请求待对账 · "+e.tts_unknown.join("、"),"notice"));
  section.append(table,el("p",`模型调用预计含定妆 ${m.casting}、画面检查 ${m.visual}、H3 提示词 ${m.writing}、配音 ${m.tts}。导出后仅做本地技术检查。`),
    el("p",`待定妆 ${e.pending_casting} 项。可复用配音 ${e.tts_reused.length} 句，待恢复回执 ${e.tts_receipts.length} 句。返工、网络重试和拆镜另计。`,"muted"),
    el("h3","累计使用"),
    el("p",`模型总预留 ${b.gross_reserved.model}，已核销未用名额 ${b.released_model}，已提交 ${b.submitted.model}，仍占用待结算 ${b.held.model}。`),
    el("p",`GPU 已提交 ${b.submitted.gpu}，仍占用 ${b.held.gpu}。返工已用 ${b.reserved.repair} 次，剩余 ${b.remaining.repair} 次，累计运行 ${Math.ceil(b.elapsed_seconds)} 秒。`),
    el("p","未知请求继续占用额度。预留与提交仅用于预算控制，实际费用以供应商账单为准。","muted"));
  return section;
}
function budgetChanges(offer){
  return Object.entries(offer.approved).map(([key,cap])=>
    `${budgetLabels[key]} ${offer.previous[key]} → ${cap}（增加 ${offer.increase[key]}）`);
}
async function openProjectBudget(){
  const body=$("panel-body");panelType="budget";$("panel-title").textContent="项目预算";
  body.replaceChildren(button("返回任务详情",()=>showPanel("tasks")),el("p","正在核对本版需求…"));
  try{
    const report=await api("episode-budget",{});
    if(panelType!=="budget"||report.project!==state.project_id)return;
    const back=button("返回任务详情",()=>showPanel("tasks"));
    body.replaceChildren(back,budgetFacts(report));
    if(report.grants.length){
      const history=el("details");history.append(el("summary","查看本项目额度变更"));
      for(const g of report.grants)history.append(el("p",new Date(g.at*1000).toLocaleString()+" · "+budgetChanges(g).join("，")));
      body.append(history);
    }
    if(!report.frozen){body.append(el("p","本项目还未建立冻结预算。预检不会改变额度。"));return;}
    if(dirty||formDirty){body.append(el("p","以上按已保存的分镜估算。请先保存修改，再调整额度。","notice"));return;}
    const edit=el("details",undefined,"director-status"),inputs={},approval=el("div");
    let revision=0;
    edit.append(el("summary","调整本项目上限"),el("p","只填写需要增加的新上限。下一步会显示变更明细，确认前不生效。"));
    for(const [key,label] of Object.entries(budgetLabels)){
      const row=el("label",undefined,"budget-field"),input=el("input");
      input.type="number";input.min=String(report.limits[key]+1);input.step="1";input.placeholder="保持不变";
      input.oninput=()=>{revision++;approval.replaceChildren();};inputs[key]=input;
      row.append(el("span",label+" · 当前 "+report.limits[key]),input);edit.append(row);
    }
    const preview=button("预览变更",async()=>{
      preview.disabled=true;approval.replaceChildren();
      const requested=revision;
      const targets=Object.fromEntries(Object.entries(inputs).filter(([,i])=>i.value!=="").map(([k,i])=>[k,Number(i.value)]));
      try{
        const offer=await api("prepare-budget-increase",{scope:report.scope,targets});
        if(requested!==revision||panelType!=="budget"||offer.project!==state.project_id)return;
        const text=el("label",undefined,"check"),agree=el("input");agree.type="checkbox";
        text.append(agree,el("span","我确认仅为本项目增加以上额度，后续制作可能产生额外费用。"));
        const apply=button("确认调整，不启动制作",async()=>{
          if(!agree.checked||requested!==revision||offer.project!==state.project_id||state.busy)return;
          apply.disabled=true;agree.disabled=true;
          preview.disabled=true;for(const input of Object.values(inputs))input.disabled=true;
          try{
            await api("confirm-budget-increase",{confirmation_id:offer.confirmation_id,confirmed:true});
            toast("本项目额度已更新，尚未启动制作");await refresh();
            if(panelType==="budget"&&offer.project===state.project_id)await openProjectBudget();
          }catch(e){approval.replaceChildren(el("p",e.message,"notice"));}
          finally{preview.disabled=false;for(const input of Object.values(inputs))input.disabled=false;}
        },"primary");
        apply.disabled=true;agree.onchange=()=>{apply.disabled=!agree.checked;};
        const gaps=budgetGaps(report,offer.increase);
        approval.append(el("h4","项目 "+offer.project),...budgetChanges(offer).map(line=>el("p",line)),
          el("p",gaps.length?"调整后仍有缺口 · "+gaps.join("，"):"仍须按实际工作量逐项预留和审核。",gaps.length?"notice":"muted"),text,apply);
      }catch(e){approval.replaceChildren(el("p",e.message,"notice"));}
      finally{preview.disabled=false;}
    });
    edit.append(preview,approval);body.append(edit);
  }catch(e){body.append(el("p",e.message,"notice"));}
}
async function openListeningReview(){
  const body=$("panel-body");panelType="listening";$("panel-title").textContent="成片听审";
  const back=button("返回任务详情",()=>{body.querySelector("audio")?.pause();showPanel("tasks");});
  body.replaceChildren(back);
  try{
    const reply=await api("listening-review",{});
    if(panelType!=="listening"||reply.project!==state.project_id)return;
    const s=reply.speech,audio=el("audio");audio.controls=true;audio.preload="metadata";audio.src=reply.media;
    body.append(el("p","待核对版本 · 未正式交付。播放成片混音，定位问题前一秒。"),audio);
    const seek=at=>{audio.currentTime=Math.max(0,at-1);audio.play().catch(e=>toast(e.message));};
    const labels={missing:"可能漏句",repeated:"可能重复",different_or_alignment_uncertain:"内容或时间待核对",alignment_uncertain:"时间对齐不确定",unverified:"未核验"};
    const unresolved=s.reason==="submission_unknown";
    body.append(el("p",unresolved?"请求结果未知，请先对账，不会自动重发。":`剩余识别额度 ${reply.remaining} 次。重做配音后会重新混音、核对和复审。`,"muted"));
    if(!reply.remaining)body.append(el("p","识别额度不足时保留问题，请先检查声音核对设置。","notice"));
    for(const line of s.lines.filter(l=>l.status!=="matched")){
      const row=el("section",undefined,"director-status");
      row.append(el("h3",`${line.line_id} · ${labels[line.status]||"待核对"}`),el("p",line.expected));
      if(line.observed)row.append(el("p","识别结果 · "+line.observed,"muted"));
      const actions=el("div",undefined,"panel-actions");
      if(Number.isFinite(line.start))actions.append(button("试听 "+time(line.start),()=>seek(line.start)));
      const redo=button("重做这句配音",async()=>{
        if(state.busy||reply.project!==state.project_id)return;
        audio.pause();closePanel();
        await perform("regenerate-voice",{line_id:line.line_id,listening_source:s.source_job});
      });
      redo.disabled=unresolved||!reply.remaining||!!s.reason||dirty||formDirty;
      actions.append(redo);row.append(actions);body.append(row);
    }
    for(const extra of s.unassigned_sentences||[])body.append(button("试听未对齐内容 "+time(extra.start),()=>seek(extra.start)));
  }catch(e){body.append(el("p",e.message,"notice"));}
}

function renderTasks(){
  const body=$("panel-body"),retryFailed=body.querySelector("#retry-failed")?.checked||false;
  const opened=new Set([...body.querySelectorAll("details[open] > summary")].map(s=>s.textContent));
  body.replaceChildren();body.append(el("p",state.phase,"muted"));
  if(state.error)body.append(el("p",displayError(state.error),"notice"));
  const history=el("details",undefined,"inline-report");
  history.append(el("summary","查看任务记录与日志"));
  renderRecoveryTasks(body);
  if(state.next_action==="resume-preview"&&!state.repair_batch)
    body.append(button("预览并继续制作",openResumePreview,"primary"));
  if(state.next_action==="make"||state.next_action==="resume-original"){
    const original=state.next_action==="resume-original";
    const input=el("input"),label=el("label",undefined,"check");
    input.type="checkbox";input.id="retry-failed";input.checked=retryFailed;
    label.append(input,el("span","问题已处理，重试已知失败的任务"));
    const resume=button(original?"继续复核原任务":"继续制作",async()=>{
      if(original&&(!state.current_form||dirty||formDirty))return toast("请先打开原项目并保存修改，再核对当前回执。");
      closePanel();await start("make",{retry_failed:input.checked});
    },"primary");
    const target=original?body.querySelector(".recovery-row"):body;
    target.append(resume);
    if(state.jobs.some(j=>j.state==="failed")||retryFailed)target.append(label);
    else history.append(label);
  }
  if(state.project_id&&!state.busy&&state.shots?.length&&state.production_strategy!=="manual"&&
     !state.recovery_tasks?.some(t=>t.action==="episode-budget")){
    const actions=el("div",undefined,"panel-actions");
    actions.append(button("查看本集预算",openProjectBudget));
    body.append(actions);
  }
  if(state.jobs.length){const table=el("table",undefined,"task-table"),head=el("tr");for(const text of ["任务","编号","状态","次数"])head.append(el("th",text));table.append(head);for(const j of state.jobs){const row=el("tr");const status=el("td",(j.previous?"上版 · ":"")+(states[j.state]||j.state));status.dataset.state=j.state;row.append(el("td",kinds[j.kind]||j.kind),el("td",j.id),status,el("td",String(j.attempts)));if(j.error)row.title=j.error;table.append(row);}history.append(table);}
  if(state.director){const d=state.director,b=d.budget;const block=el("section",undefined,"director-status");block.append(el("h3","Agent 当前制作"),el("p",`阶段：${directorStages[d.stage]||kinds[d.stage]||d.stage||"准备"} · 对象：${d.current_target||"整集"}`),el("p",d.current_decision?.reason||"等待下一项有效证据"));if(b)block.append(el("p",`预算已预留：模型 ${b.reserved.model}/${b.limits.max_model_calls} · GPU ${b.reserved.gpu}/${b.limits.max_gpu_tasks} · 返工 ${b.reserved.repair}/${b.limits.max_episode_repairs}`),el("p",`已提交：模型 ${b.submitted.model} · GPU ${b.submitted.gpu}。${b.estimated_cost===null?"未配置费用估算；实际费用以供应商账单为准。":`估算 ${b.estimated_cost}；实际计费尚未对账。`}`,"muted"));if(!state.repair_batch)for(const p of d.remaining_problems||[])block.append(el("p",`${(p.objects||[]).join("、")}：${p.message}`));for(const p of d.exceptions||[])block.append(el("p",`${p.shot_id} · ${p.resolution||"残余异常"}`));body.append(block);}
  if(state.director){if(state.director_current||state.human_reviews?.length)renderPendingQueue(body,state.director);renderDirectorProblem(body,state.director);renderRepairSummary(body,state.director,state.repair_batch);renderAuditStatus(body,state.director);}
  if(state.logs.length)history.append(el("pre",state.logs.join("\n"),"log-view"));
  if(state.jobs.length||state.logs.length||history.children.length>1)body.append(history);
  if(state.report){const report=el("details");report.append(el("summary",state.report.ok?"环境检查通过 · 展开详情":"环境检查需要处理 · 展开详情"),el("pre",JSON.stringify(state.report.report,null,2),"report-view"));body.append(report);}
  for(const summary of body.querySelectorAll("details > summary"))
    if(opened.has(summary.textContent))summary.parentElement.open=true;
}

for(const b of document.querySelectorAll("[data-view]"))b.onclick=()=>changeView(b.dataset.view);
$("production-home").onclick=()=>changeView(state.shots.length?lastStage:"script");
for(const b of document.querySelectorAll("[data-panel]"))b.onclick=()=>showPanel(b.dataset.panel);
for(const id of ["story-name","story-seconds","story-aspect","story-static","story-hd","story-strategy","story-text"])$(id).addEventListener("input",changedForm);
$("script-inspector").onchange=e=>changeGeneration(e.target);
$("refresh-spec").onclick=e=>changeGeneration(e.currentTarget);
$("save-project").onclick=()=>saveScriptProject("save_project");
$("cloud-check").onclick=checkCloud;
$("check-for-redo").onclick=checkCloudHere;
$("check-key").onclick=async()=>{await changeView("settings");$("setting-key")?.focus();};
$("copy-for-model").onclick=()=>saveScriptProject("copy_script");
$("copy-script").onclick=()=>saveScriptProject("copy_script");
$("film-inspector").onscroll=updateCostJump;
$("cost-jump").onclick=()=>{
  const target=$($("cost-jump").getAttribute("aria-controls"));
  target.focus({preventScroll:true});target.scrollIntoView({block:"start"});
  updateCostJump();
};
for(const id of ["framing","camera","lighting","mood","action","duration","prompt"])$(id).addEventListener("input",setDirty);
for(const id of ["video-prompt","image-route","video-mode","end-frame-choice","end-frame-prompt","native-audio","allow-native-dialogue","soundscape","music-prompt"])$(id).addEventListener("input",()=>{setDirty();updateRouteNote();});
$("make-keyframes").onclick=()=>start("keyframes",{},true);$("continue-gallery").onclick=()=>start("make");
$("redo-video").onclick=()=>start("regenerate-video",{shot_id:shot()?.shot_id});
$("redo-upscale").onclick=()=>start("regenerate-upscale",{shot_id:shot()?.shot_id});
$("upload-end-frame").onclick=async()=>{if(state.busy||!shot()||!await saveShot())return;const s=shot();$("reference-file").accept=".png,.jpg,.jpeg,.webp";$("reference-file").onchange=async e=>{const file=e.target.files[0];if(!file)return;const asset_id=(`end_${s.shot_id}_${Date.now().toString(36)}`).slice(0,64);try{await uploadLibrary(file,{asset_id,name:`镜头 ${s.index} 尾帧`,kind:"end_frame",description:"用户提供的明确结束姿势与构图"});inspectorKey="";await perform("edit",{shot_id:s.shot_id,end_frame:{asset_id,version:1,purpose:"end_frame",target_id:s.shot_id}},"尾帧已导入并绑定");}catch(ex){error(ex.message);}finally{e.target.value="";e.target.accept=".png,.jpg,.jpeg,.webp,.mp4,.wav,.mp3";}};$("reference-file").click();};
$("make").onclick=$("script-make").onclick=()=>start();$("plan-only").onclick=()=>start("plan");$("save-shot").onclick=saveShot;
$("discard-shot").onclick=discardShot;
$("redo").onclick=()=>start("regenerate",{shot_id:shot()?.shot_id});$("listen").onclick=listen;
$("previous").onclick=()=>selectShot(selected-1);$("next").onclick=()=>selectShot(selected+1);$("play").onclick=togglePlay;
$("preview-video").ontimeupdate=()=>{elapsed=$("preview-video").currentTime;updateClock();};$("preview-video").onended=stopPlayback;
$("preview-video").onloadedmetadata=()=>{const video=$("preview-video");if(pendingSeek?.src===video.dataset.clip){video.currentTime=TimelineMath.clamp(pendingSeek.time,0,video.duration);elapsed=video.currentTime;pendingSeek=null;}updateClock();};
$("preview-video").onerror=()=>{if($("preview-video").dataset.clip)error("视频素材无法播放，请打开成片或检查文件。");};
$("preview-image").onerror=()=>error("镜头画面已移动或损坏，请重新制作。");
$("zoom").onchange=fitFrame;new ResizeObserver(fitFrame).observe(document.querySelector(".frame-well"));
$("timeline-scale").onchange=()=>{stripKey="";renderStrip();revealTimelineCursor();};$("timeline-out").onclick=()=>changeTimelineScale(-1);$("timeline-in").onclick=()=>changeTimelineScale(1);
new ResizeObserver(()=>{if(state){stripKey="";renderStrip();}}).observe($("timeline-scroll"));
function rulerTime(event){return TimelineMath.clamp((event.clientX-$("timeline-ruler").getBoundingClientRect().left)/timelineLayout.pixelsPerSecond,0,timelineLayout.total);}
$("timeline-ruler").onpointerdown=event=>{if(event.button!==0||!state?.shots.length)return;event.preventDefault();$("timeline-ruler").focus();$("timeline-ruler").setPointerCapture(event.pointerId);scrubTime=rulerTime(event);updateTimelineCursor();};
$("timeline-ruler").onpointermove=event=>{if(scrubTime!==null){scrubTime=rulerTime(event);updateTimelineCursor();}};
$("timeline-ruler").onpointerup=event=>{if(scrubTime===null)return;const target=rulerTime(event);scrubTime=null;seekTimeline(target).catch(e=>error(e.message));};
$("timeline-ruler").onpointercancel=()=>{scrubTime=null;updateTimelineCursor();};
$("timeline-ruler").onkeydown=event=>{let target=timelineTime(),step=event.shiftKey?1:.1;if(event.key==="ArrowLeft")target-=step;else if(event.key==="ArrowRight")target+=step;else if(event.key==="Home")target=0;else if(event.key==="End")target=timelineLayout.total;else return;event.preventDefault();seekTimeline(target).catch(e=>error(e.message));};
$("empty-script").onclick=()=>state.shots.length?start():changeView("script");$("details").onclick=()=>showPanel("tasks");$("stop").onclick=()=>perform("stop",{},"已请求停止；正在执行的任务会保存结果");
$("pause").onclick=()=>perform("pause",{},"已请求暂停；已提交任务会保存，继续制作时恢复");
$("close-panel").onclick=closePanel;$("panel").addEventListener("close",()=>{
  $("panel-body").querySelector("audio")?.pause();panelType="";
});
$("dismiss-error").onclick=()=>{dismissedError=state?.error||"";$("error-banner").hidden=true;};
$("error-details").onclick=()=>showPanel("tasks");
$("enhance").onclick=()=>start("enhance",{},true);
$("open-output").onclick=()=>perform("open",{target:"output"});$("open-folder").onclick=()=>perform("open",{target:"folder"});
$("open-review").onclick=()=>perform("open",{target:"review-preview"});
$("show-review").onclick=()=>state.repair_batch?openHumanReview():changeView("film");
$("show-pending").onclick=()=>{
  if(state.next_action==="confirm-edits")return openEditedReview();
  if(state.next_action==="replace-tail")return openTailTask(pendingTail());
  if(state.repair_batch&&["episode-budget","resume-preview"].includes(state.next_action))return openRepairBatch();
  if(["human-review","resume-preview"].includes(state.next_action))return openHumanReview();
  switch($("show-pending").dataset.action){
    case "review-warning": return openDeliveryWarning();
    case "casting": libraryMode=false;sectionCharacter=state.casting_tasks?.[0]?.character_id||"";return changeView("characters");
    case "resolve-references": return openReferenceReview();
    case "listening-review": showPanel("tasks");return openListeningReview();
    case "episode-budget": showPanel("tasks");return openProjectBudget();
    default: showPanel("tasks");
  }
};
$("import").onclick=()=>$("file-input").click();$("file-input").onchange=async()=>{
  const file=$("file-input").files[0];if(!file)return;
  if(file.size>10*1024*1024){error("文件不能超过 10MB");return;}
  if($("story-text").value.trim()&&!window.confirm("导入文件将替换当前剧本正文，继续吗？"))return;
  try{const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(",")[1]);reader.onerror=reject;reader.readAsDataURL(file);});const result=await api("import",{name:file.name,content});$("story-text").value=result.story;changedForm();toast("已导入 "+file.name);}catch(e){error(e.message);}finally{$("file-input").value="";}
};
document.addEventListener("keydown",e=>{
  if($("cloud-confirm").open){if(e.ctrlKey&&e.key==="Enter")e.preventDefault();return;}
  if($("panel").open)return;
  if(e.ctrlKey&&e.key==="Enter"){
    e.preventDefault();
    const action=view==="script"?$("script-make"):view==="images"&&$("make").hidden?$("continue-gallery"):$("make");
    if(!e.repeat&&!e.isComposing&&!action.hidden&&!action.disabled)action.click();
  }
  if(e.ctrlKey&&e.key.toLowerCase()==="o"){e.preventDefault();changeView("script");$("file-input").click();}
});
let polling=false;
async function poll(){if(polling)return;polling=true;try{await refresh();}catch(e){error("工作台连接中断，请重新打开窗口。未保存的文本仍保留在当前窗口。");}finally{polling=false;}}
poll();setInterval(poll,1200);
