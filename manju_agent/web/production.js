/* Production routes stay inside the existing director desk. */
const routeFields={image_workflow:"文生图工作流",reference_image_workflow:"参考图生成 / 编辑工作流",video_workflow:"首帧 · 快速工作流",first_last_workflow:"首尾帧 · 快速工作流",ref2va_workflow:"Ref2VA · 基础工作流",fine_video_workflow:"首帧 · 精修工作流",fine_first_last_workflow:"首尾帧 · 精修工作流",fine_ref2va_workflow:"Ref2VA · 精修工作流"};
function buildProductionSettings(){
  const s=state.settings,q=s.quality,cloud=$("story-cloud").checked;
  const routes=settingsGroup(cloud?"本地生成路线与配置状态":"生成路线与配置状态",cloud?
    "以下为本地工作流设置。云端模型与清晰度在剧本页选择。":
    "新增权重由你下载。工作流登记路径可修改；缺少模型的路线不会阻塞现有文生图和首帧制作。");
  for(const [key,label]of Object.entries(routeFields))settingField(routes,label,"setting-route-"+key,s.generation?.[key]||"",{note:Object.values(state.routes||{}).find(r=>r.path===s.generation?.[key])?.note||"保存后检查环境，核对节点与模型兼容性"});
  const mp=settingField(routes,"生成分辨率（百万像素）","setting-megapixels",s.generation?.megapixels??0.5,{note:"8GB 显存先用短镜头小尺寸验证；参考越多、基础采样越长，耗时越高。"});mp.type="number";mp.min="0.1";mp.max="4";mp.step="0.1";
  const seconds=settingField(routes,"单段动态镜头时长上限（秒）","setting-video-limit",s.generation?.max_video_seconds??8);seconds.type="number";seconds.min="4";seconds.max="15";
  const up=s.upscale||{},upscale=settingsGroup("视频放大与成片尺寸",cloud?
    "云端原版清晰度由剧本页决定。原版交付后，可在成片页点击「本地放大」另存高清版。":
    "自主制作先保存直出版，可在剧本页预选高清，或出片后再精修。放大失败沿用原片。");
  for(const [id,label,items,value]of [["setting-upscale-enabled","手动模式视频放大",[["on","启用 · SeedVR2 放大"],["off","关闭 · 使用原视频"]],up.enabled?"on":"off"],["setting-upscale-split","显存分块",[["on","分块处理 · 8GB 显存推荐"],["off","不分块"]],up.split_latent===false?"off":"on"]]){const l=el("label",label,"setting-field"),select=choice(items,label);select.id=id;select.value=value;select.onchange=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";};l.append(select);upscale.append(l);}
  const multiplier=settingField(upscale,"放大倍数","setting-upscale-multiplier",up.multiplier??2,{note:cloud?"本地放大按原版尺寸计算，倍数越高，耗时与显存占用越多。":"默认 2 倍。成片尺寸单独设置；高分辨率会增加耗时与显存占用。"});multiplier.type="number";multiplier.min="1.25";multiplier.max="4";multiplier.step="0.25";
  settingField(upscale,"SeedVR2 工作流","setting-upscale-workflow",up.workflow||"workflows/seedvr2-upscale.json",{note:state.routes?.upscale?.note||"保存后检查节点和权重状态"});
  const sizeLabel=el("label",cloud?"本地制作成片分辨率":"成片分辨率","setting-field"),sizes=[["720","720p · 快速预览"],["1080","1080p · 推荐成片"],["1440","1440p · 更高分辨率"],["2160","2160p · 高负载"]],short=Math.min(s.media?.width||720,s.media?.height||1280);if(!sizes.some(([v])=>Number(v)===short))sizes.push([String(short),short+"px 短边 · 当前配置"]);const size=choice(sizes,"成片分辨率");size.id="setting-export-size";size.value=String(short);size.onchange=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";};sizeLabel.append(size,el("small",cloud?"此项不改变云端原版或本地放大版的尺寸。":"根据项目横竖屏比例导出；不会把放大结果缩回原来的 720p。"));upscale.append(sizeLabel);
  const review=settingsGroup("视频抽帧检查","覆盖首尾与转头、遮挡等风险区域，逐人对照原定妆与已通过关键帧。仅检查实际采样帧，不能证明全帧无异常。自主制作始终执行视觉检查。");
  const mode=choice([["off","关闭"],["review","检查 · 人工确认问题"],["repair","检查 · 明确问题最多重做一次"]],"视频检查模式");mode.id="setting-video-quality-mode";mode.value=q.video_enabled?(q.video_auto_repair?"repair":"review"):"off";mode.onchange=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";};review.append(mode);
  for(const [id,label,value,min,max]of [["setting-video-calls","项目累计视频检查次数上限",q.max_video_review_calls??20,1,200],["setting-video-repairs","项目累计视频重做上限",q.max_video_repairs??3,0,30]]){const input=settingField(review,label,id,value);input.type="number";input.min=String(min);input.max=String(max);}
  const sampling=q.video_sampling||{};
  for(const [key,label,value,min,max]of [["base_frames","基础采样帧数（含首尾）",8,2,32],["max_frames","单次检查最多输入帧数",20,2,64],["interval_frames","每个问题区间采样帧数",5,3,12],["risk_window_seconds","问题前后扩展时间（秒）",1,.1,5],["max_extra_reviews","最多补充视觉请求",1,0,3],["frame_width","采样图片宽度",512,128,1024]]){const input=settingField(review,label,"sampling-"+key,sampling[key]??value);input.type="number";input.min=String(min);input.max=String(max);input.step=key==="risk_window_seconds"?"0.1":"1";}
  const speech=settingsGroup(cloud?"语音识别与听审":"独立听审",cloud?"原生有声模式下，填写模型且上限大于 0 时，将上传每镜对白音轨进行识别，费用另计。与独立听审共用上限。":"一键制作导出后只做本地技术检查。以下识别设置仅供独立听审使用。");
  settingField(speech,"识别模型（留空关闭）","setting-asr-model",q.asr_model||"",{note:"本地已接入 Recognition SDK；具体模型的账号权限与识别效果尚待真实验证。"});
  const asr=settingField(speech,"项目识别请求上限","setting-asr-calls",q.asr_max_calls??0);asr.type="number";asr.min="0";asr.max="200";
  const media=settingsGroup("预览、精修与混音",cloud?"云端原声按原音量保留。H3 原声音量只用于本地制作。":"快速预览沿用已有 FL2VA Turbo 工作流；精修使用独立20步基础采样工作流。Ref2VA 不加载 FL2VA Turbo LoRA。两种配置均可在镜头确认后执行 SeedVR2 放大。");
  const profile=choice([["preview","快速预览"],["fine","精修 · 基础采样 / 高质量编码"]],"制作与导出配置");profile.id="setting-export-profile";profile.value=s.media?.export_profile||"preview";profile.onchange=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";};media.append(profile);
  for(const [name,label,value]of [["native_audio_gain","H3 原声音量",0.35],["ambience_gain","环境音 / 音效音量",0.35],["music_gain","配乐音量",0.18]]){const i=settingField(media,label,"setting-"+name,s.media?.[name]??value);i.type="number";i.min="0";i.max="2";i.step="0.05";}
}
function productionSettings(){const short=Number($("setting-export-size").value),aspect=state.settings.media?.width>state.settings.media?.height?"16:9":"9:16",long=Math.round(short*16/9/2)*2;return {generation:{...Object.fromEntries(Object.keys(routeFields).map(k=>[k,$("setting-route-"+k).value.trim()])),megapixels:Number($("setting-megapixels").value),max_video_seconds:Number($("setting-video-limit").value)},upscale:{enabled:$("setting-upscale-enabled").value==="on",workflow:$("setting-upscale-workflow").value.trim(),multiplier:Number($("setting-upscale-multiplier").value),split_latent:$("setting-upscale-split").value==="on"},media:{width:aspect==="16:9"?long:short,height:aspect==="16:9"?short:long,export_profile:$("setting-export-profile").value,...Object.fromEntries(["native_audio_gain","ambience_gain","music_gain"].map(k=>[k,Number($("setting-"+k).value)]))}};}
function renderUpscale(){
  if(state.project?.production_mode==="cloud"){
    $("redo-upscale").hidden=true;
    $("upscale-note").textContent="原版交付后，可在成片页点击「本地放大」另存高清版。";
    return;
  }
  const manual=state.form.strategy==="manual";$("redo-upscale").hidden=!manual;if(!manual){$("upscale-note").textContent="请在成片页启动高清精修，直出版会保留。";return;}const s=shot(),up=state.settings.upscale,info=s?.upscale,metrics=info?.metrics?.output;$("redo-upscale").disabled=state.busy||requestBusy||!s||s.workflow_kind==="text_to_image"||state.form.static_only||!up?.enabled;$("upscale-note").textContent=!up?.enabled?"视频放大已关闭，可在设置中启用。":state.form.static_only||s?.workflow_kind==="text_to_image"?"当前为静态运镜，不执行视频放大。":metrics&&info.state==="succeeded"?`SeedVR2 已完成 · ${metrics.width}×${metrics.height} · ${metrics.fps}fps。单独重做会复用 H3 原视频。`:`SeedVR2 ${up.multiplier} 倍 · ${states[info?.state]||"等待制作"}。确认动态视频后放大，可单独重做。`;}
function videoQualitySettings(){const mode=$("setting-video-quality-mode").value;return {video_enabled:mode!=="off",video_auto_repair:mode==="repair",max_video_review_calls:Number($("setting-video-calls").value),max_video_repairs:Number($("setting-video-repairs").value),video_sampling:Object.fromEntries(["base_frames","max_frames","interval_frames","risk_window_seconds","max_extra_reviews","frame_width"].map(k=>[k,Number($("sampling-"+k).value)])),asr_model:$("setting-asr-model").value.trim(),asr_max_calls:Number($("setting-asr-calls").value)};}
let libraryMode=false,librarySelected="",libraryImportDraft=null,galleryKey="",videoQualityKey="";
const refKinds={character:"角色",outfit:"服装",scene:"场景",prop:"道具",composition:"构图",motion:"动作视频",end_frame:"尾帧",ambience:"环境音 / 音效",music:"配乐"};
const refKey=r=>r.asset_id+"@"+r.version;
function asRef(item,target=""){return {asset_id:item.asset_id,version:item.version,purpose:item.kind,target_id:target};}
function libraryItem(key){return (state.library||[]).find(i=>refKey(i)===key);}
function choice(items,label){const select=el("select");select.setAttribute("aria-label",label);for(const [value,text]of items){const o=el("option",text);o.value=value;select.append(o);}return select;}
function bindRefs(target,items,selected,title){
  const box=$(target);box.replaceChildren();box.append(el("h3",title));
  if(!items.length){box.append(el("p","请在角色页的参考素材库导入图片或动作视频。","detail-note"));return;}
  for(const i of items){const row=el("div",undefined,"reference-binding"),label=el("label",undefined,"check"),input=el("input");input.type="checkbox";input.dataset.ref=refKey(i);input.checked=selected.some(r=>refKey(r)===refKey(i));input.onchange=setDirty;label.append(input,el("span",`${refKinds[i.kind]} · ${i.name||i.asset_id} v${i.version}`));row.append(label);
    const targetId=choice([["","按用途参考 · 不绑定对象 ID"],...(state.reference_targets?.[i.kind]||[]).map(([id,name])=>[id,id+" · "+name])],`${i.name||i.asset_id} 对应 ID`);targetId.value=selected.find(r=>refKey(r)===refKey(i))?.target_id||"";targetId.dataset.target=refKey(i);targetId.onchange=setDirty;row.append(targetId);box.append(row);}
}
function chosenRefs(target){return [...$(target).querySelectorAll("input[type=checkbox]:checked")].map(c=>asRef(libraryItem(c.dataset.ref),[...$(target).querySelectorAll("[data-target]")].find(t=>t.dataset.target===c.dataset.ref)?.value.trim()||""));}
// Keep even unavailable historic bindings intact until the user explicitly removes them.
function bindCloudVideoRefs(refs){
  const box=$("video-ref-bindings");
  box.replaceChildren();
  box.hidden=!refs.length;
  if(!refs.length)return;
  box.append(el("h3","已有视频参考"),el("p","云端动态镜头不支持额外视频参考。请取消勾选后保存。","notice"));
  for(const ref of refs){
    const label=el("label",undefined,"check"),input=el("input"),item=libraryItem(refKey(ref));
    input.type="checkbox";input.checked=true;input.dataset.ref=refKey(ref);input.onchange=setDirty;
    label.append(input,el("span",`${item?.name||ref.asset_id} v${ref.version}${ref.target_id?" · "+ref.target_id:""}`));
    box.append(label);
  }
}
function selectedVideoRefs(){
  if(state.project?.production_mode!=="cloud")return chosenRefs("video-ref-bindings");
  const removed=new Set([...$("video-ref-bindings").querySelectorAll("input")].filter(c=>!c.checked).map(c=>c.dataset.ref));
  return (shot()?.video_references||[]).filter(ref=>!removed.has(refKey(ref)));
}
function fillProduction(s){
  fillShotCast(s);
  const cloud=state.project?.production_mode==="cloud";
  $("image-route").value=s?.image_route||"text";$("video-mode").value=s?.workflow_kind==="text_to_image"?"static":s?.video_mode||"first_frame";
  $("video-prompt").value=s?.video_prompt||"";$("end-frame-prompt").value=s?.end_frame_prompt||"";$("native-audio").value=s?.native_audio||"mute";$("allow-native-dialogue").checked=s?.allow_native_dialogue||false;$("soundscape").value=s?.soundscape||"";$("music-prompt").value=s?.music_prompt||"";$("compiled-prompt").textContent=s?.compiled_video_prompt||"制作动态镜头后，实际提交的结构化提示词会显示在这里。";
  const pinned=new Set([...(s?.image_references||[]),...(s?.video_references||[]),...(s?.end_frame?[s.end_frame]:[])].map(refKey));
  const available=(state.library||[]).filter(i=>!state.character_lock_enabled||!["character","outfit"].includes(i.kind)||
    pinned.has(refKey(i))||i.casting_origin?.project_id===state.project_id);
  const images=available.filter(i=>i.media_type==="image"),video=available.filter(i=>["image","video"].includes(i.media_type));
  bindRefs("image-ref-bindings",images,s?.image_references||[],"关键帧参考 · 最多3张");
  if(cloud)bindCloudVideoRefs(s?.video_references||[]);
  else{
    $("video-ref-bindings").hidden=false;
    bindRefs("video-ref-bindings",video,s?.video_references||[],"Ref2VA 参考 · 最多8份 / 2段视频");
  }
  $("compiled-prompt-label").textContent=cloud?"查看实际提交的云端视频提示词":"查看实际提交的 H3 提示词";
  $("video-prompt").placeholder=cloud?"描述动作与运镜，制作时会结合镜头和台词时序生成云端提示词":"起始状态 → 连续动作 → 结束状态；制作时按实际时长重写为 H3 官方格式";
  $("end-frame-prompt").placeholder=cloud?"明确结束姿势与构图，尾帧使用项目图片模型生成":"明确结束姿势与构图；需要已配置参考编辑路线";
  $("native-audio-field").firstChild.nodeValue=cloud?"原生声音（云端仅支持静音）":"H3 原生声音";
  $("native-dialogue-field").lastChild.nodeValue=cloud?"允许原声与配音混用（云端不支持，请取消勾选）":"已确认原声与 CosyVoice 对白不会重复，允许混用";
  if(cloud&&!s?.compiled_video_prompt)$("compiled-prompt").textContent="制作动态镜头后，可在这里查看云端视频提示词。";
  for(const [id,title] of [["soundscape","环境音 / 音效描述"],["music-prompt","原生配乐描述"]]){
    const field=$(id),label=field.closest("label");
    label.hidden=cloud&&!field.value;
    label.firstChild.nodeValue=title+(cloud?"（仅本地生效）":"");
  }
  $("music-prompt").placeholder=cloud?"云端不使用此描述":"留空表示不生成配乐";
  const select=$("end-frame-choice"),options=[["","未绑定尾帧"],...images.map(i=>[refKey(i),`${i.name||i.asset_id} · v${i.version}`])];
  if(cloud&&s?.end_frame&&!images.some(i=>refKey(i)===refKey(s.end_frame)))
    options.push([refKey(s.end_frame),`${s.end_frame.asset_id} · v${s.end_frame.version} · 素材待核对`]);
  select.replaceChildren();
  for(const [value,text]of options){const o=el("option",text);o.value=value;select.append(o);}
  select.value=s?.end_frame?refKey(s.end_frame):"";
  updateRouteNote();
}
function updateRouteNote(){
  const project=state.project,cloud=project?.production_mode==="cloud";
  const mode=$("video-mode").value,route=$("image-route").value;
  const fine=state.settings.media?.export_profile==="fine",videoRoute=key=>state.routes?.[key+(fine?"_fine":"")];
  const model=state.cloud_options?.video_models?.find(m=>m.id===project?.video_model);
  const noTail=cloud&&model?.api==="wan-flash-2.6";
  $("upload-end-frame").hidden=noTail;
  $("end-frame-choice").closest("label").hidden=noTail&&!$("end-frame-choice").value;
  $("end-frame-prompt").closest("label").hidden=noTail&&!$("end-frame-prompt").value;
  for(const opt of $("end-frame-choice").options)opt.disabled=noTail&&!!opt.value;
  const names={first_frame:"动态 · 首帧",first_last:"动态 · 首尾帧",ref2va:"动态 · Ref2VA 多模态参考"};
  for(const opt of $("image-route").options){
    if(opt.value==="text")opt.textContent=cloud?"云端文生图":"Z-Image 文生图";
    if(opt.value==="reference")opt.textContent=cloud?"云端参考图生成 / 编辑":"参考图生成 / 编辑"+(state.routes?.reference?.available?"":" · 需配置 / 检查");
  }
  for(const opt of $("video-mode").options){
    if(opt.value==="static")continue;
    opt.disabled=cloud&&(opt.value==="ref2va"||opt.value==="first_last"&&noTail);
    opt.hidden=opt.disabled&&mode!==opt.value;
    opt.textContent=names[opt.value]+(opt.disabled?" · 当前不可用":cloud||videoRoute(opt.value)?.available?"":" · 需配置 / 检查");
  }
  const audio=$("native-audio"),dialogue=$("allow-native-dialogue");
  for(const opt of audio.options)opt.disabled=cloud&&opt.value!=="mute";
  $("native-audio-field").hidden=cloud&&audio.value==="mute";
  $("native-dialogue-field").hidden=cloud&&!dialogue.checked;
  $("native-audio-note").hidden=cloud;
  const notes=[];
  if(cloud){
    notes.push(`项目图片模型 ${project.image_model||"待核对"}。视频模型 ${model?.label||project.video_model||"待核对"}。云端成片使用独立配音。`);
    if(mode==="ref2va")notes.push("云端不支持 Ref2VA，请改用首帧。");
    if(mode==="first_last"&&noTail)notes.push("当前模型不支持尾帧，请改用首帧。");
    if(audio.value!=="mute")notes.push("请将原生声音改为静音。");
    if(dialogue.checked)notes.push("请取消原声与对白混用。");
  }else{
    const values=[state.routes?.[route],mode!=="static"?videoRoute(mode):null].filter(Boolean);
    notes.push(values.map(i=>i.note).join("；"));
    if(mode==="ref2va")notes.push("。参考编号由实际输入顺序生成；视频只引用画面，不引用其原音频。");
  }
  if(mode!=="static"&&state.form.static_only)notes.push(" 当前处于全局静态预览；只重做动态镜头会启用按镜头制作，也可在剧本页取消静态预览。");
  $("route-note").textContent=notes.join("");
}
function productionFields(){
  const mode=$("video-mode").value,key=$("end-frame-choice").value,end=libraryItem(key);
  const saved=state.project?.production_mode==="cloud"?shot():null;
  const previousMode=saved?.workflow_kind==="text_to_image"?saved.video_mode:null;
  const tail=saved?.end_frame&&key===refKey(saved.end_frame)?saved.end_frame:end?{...asRef(end),purpose:"end_frame"}:null;
  return {
    video_prompt:$("video-prompt").value,image_route:$("image-route").value,
    workflow_kind:mode==="static"?"text_to_image":"image_to_video",
    video_mode:mode==="static"?previousMode||"first_frame":mode,
    image_references:chosenRefs("image-ref-bindings"),video_references:selectedVideoRefs(),
    end_frame:tail,end_frame_prompt:$("end-frame-prompt").value,
    native_audio:$("native-audio").value,allow_native_dialogue:$("allow-native-dialogue").checked,
    soundscape:$("soundscape").value,music_prompt:$("music-prompt").value
  };
}
function markGalleryShot(grid){
  const current=grid.querySelector('.gallery-image[aria-current="true"]');
  const next=grid.children[selected]?.querySelector(".gallery-image");
  if(current===next)return;
  current?.removeAttribute("aria-current");
  next?.setAttribute("aria-current","true");
}
function renderGallery(){
  if(view!=="images")return;
  const grid=$("keyframe-grid");
  const key=JSON.stringify([state.shots,state.characters,state.busy,state.character_lock_enabled,state.casting_ready,needsCloudCheck()]);
  if(galleryKey===key)return markGalleryShot(grid);
  galleryKey=key;grid.replaceChildren();
  for(const s of state.shots){
    const f=el("figure"),b=button("",async()=>{if(await selectShot(s.index-1))await changeView("storyboard");},"gallery-image");b.setAttribute("aria-label",`编辑镜头 ${s.index}`);
    if(s.image){const im=el("img");im.src=s.image;im.alt=framingLabel(s.framing);b.append(im);}else b.append(el("span","画面待生成"));
    f.append(b,el("figcaption",`镜头 ${String(s.index).padStart(2,"0")} · ${framingLabel(s.framing)}`),el("p",s.action),el("p",s.scene_description,"muted"),el("p",s.characters.map(r=>state.characters.find(c=>c.character_id===r.character_id)?.name+(r.outfit_id?" · "+r.outfit_id:"")).join("、")||"无人物","muted"));
    if(s.prop_descriptions?.length)f.append(el("p","道具 · "+s.prop_descriptions.join("、"),"muted"));
    const approval=s.director_assessment;
    const status=s.stale?"旧画面 · 待更新":s.editorial?.status==="accepted_manual"||approval?.actor==="user"?"已人工采用":
      approval?.status==="accepted_defective"?"已采用 · 待复看":approval?.status==="accepted_agent"?"导演已检查并采用":
      s.quality?qualityLabels[s.quality.status]:s.image?"待人工检查 · 未自动检查":"待制作";
    f.append(el("p",status,"gallery-status"));
    if(s.editorial&&!s.stale){const accept=button("采用当前关键帧",()=>perform("approve-keyframe",{shot_id:s.shot_id,review_id:s.editorial.review_id,job_id:s.editorial.selected_job},"关键帧已采用"));accept.disabled=state.busy;f.append(accept);}
    grid.append(f);
  }
  if(!state.shots.length)grid.append(el("p","先生成分镜，再制作整集关键帧。","muted"));
  markGalleryShot(grid);
  const ready=state.shots.length&&state.shots.every(s=>!s.stale&&s.editorial?.status==="accepted_manual");
  $("make-keyframes").disabled=state.busy||needsCloudCheck()||!state.shots.length||(state.character_lock_enabled&&!state.casting_ready);
  $("continue-gallery").disabled=state.busy||needsCloudCheck()||!state.shots.length||(state.character_lock_enabled&&!ready);
  let confirm=$("approve-episode");if(!confirm){confirm=button("确认整集当前关键帧",()=>perform("approve-episode",{},"整集关键帧已人工采用"));confirm.id="approve-episode";$("continue-gallery").before(confirm);}
  confirm.hidden=!state.character_lock_enabled;confirm.disabled=state.busy||!state.shots.length||!state.shots.every(s=>s.editorial&&!s.stale);
}
async function uploadLibrary(file,data){if(file.size>128*1024*1024)throw Error("素材不能超过128MB");const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(",")[1]);reader.onerror=reject;reader.readAsDataURL(file);});await api("import-asset",{...data,filename:file.name,content});await refresh();}
function libraryPreview(item, className="",label=""){
  if(!item.url)return el("span","素材不可预览",className||"muted");
  const im=el("img");im.src=item.url;im.alt=label;im.className=className;
  im.onerror=()=>im.replaceWith(el("span","素材不可预览 · 请导入新版本",className||"muted"));
  return im;
}
function buildLibrary(){
  $("section-actions").append(button("返回角色设定",()=>{libraryMode=false;sectionKey="";renderSection();}));
  const body=$("section-body"),items=state.library||[];const list=el("div",undefined,"project-list");
  for(const i of items){const row=button("",()=>{librarySelected=refKey(i);sectionKey="";renderSection();},"workspace-project");selectedRow(row,librarySelected===refKey(i));const art=el("span",undefined,"project-art");if(i.media_type==="image")art.append(libraryPreview(i));else art.append(icon(i.media_type==="audio"?"music":"shots"));const info=el("span",undefined,"project-info");info.append(el("strong",i.name||i.asset_id),el("span",`${refKinds[i.kind]} · ${i.asset_id} · v${i.version}`),el("small",i.description));row.append(art,info);list.append(row);}body.append(list);
  if(!items.length)body.append(el("p","参考素材跨项目复用，每次导入同一个 ID 会增加版本，已绑定的旧版本保持不变。","muted"));
  const detail=detailHeading("参考素材库","人物与服装在角色页确认一次，分镜自动引用；场景、道具参考可在镜头内补充。");
  const chosen=libraryItem(librarySelected);if(chosen){if(chosen.media_type==="image")detail.append(libraryPreview(chosen,"quality-reference",chosen.name));else if(chosen.url){const m=el(chosen.media_type==="audio"?"audio":"video");m.src=chosen.url;m.controls=true;m.className="library-media";detail.append(m);}else detail.append(el("p","素材不可预览 · 请导入新版本","detail-note"));facts(detail,[["ID / 版本",`${chosen.asset_id} / v${chosen.version}`],["用途",refKinds[chosen.kind]],["说明",chosen.description]]);}
  if(state.character_lock_enabled&&chosen?.url&&["character","outfit"].includes(chosen.kind)){
    const role=state.characters.find(c=>c.character_id===sectionCharacter);
    if(role){
      const draft=castingDrafts.get(state.project_id+"/"+role.character_id);
      const outfit=chosen.kind==="outfit"?role.outfits.find(o=>o.outfit_id===draft?.outfitId):null;
      const scope=castingScope(role,chosen.kind,outfit?.outfit_id);
      const target=role.name+" · "+(outfit?outfit.description+" "+outfit.state:"人物身份");
      if(chosen.kind==="character"||outfit){
        const use=button("选用为 "+target,async()=>{
          if(!window.confirm("将「"+chosen.name+"」v"+chosen.version+" 作为 "+target+" 的参考？将记录为人工选择。"))return;
          if(await perform("use-library-portrait",{...scope,reference:asRef(chosen,outfit?.outfit_id||role.character_id)},"已确认参考版本")){
            libraryMode=false;librarySelected="";sectionKey="";renderSection();
          }
        },"primary");
        use.disabled=state.busy;detail.append(use);
      }
    }
  }
  const f=el("div",undefined,"library-import");f.append(el("h3","导入新素材 / 新版本"));
  for(const [id,label,placeholder]of [["asset-id","素材 ID","英文、数字、下划线"],["asset-name","显示名称","如 林岚 · 米色风衣"],["asset-description","保留哪些特征","发型、服装颜色、道具形状或动作用途"]]){const l=el("label",label),input=el(id==="asset-description"?"textarea":"input");input.id=id;input.placeholder=placeholder;input.value=libraryImportDraft?.[id]||"";input.oninput=()=>{libraryImportDraft={...(libraryImportDraft||{}),[id]:input.value};};l.append(input);f.append(l);}
  const kind=choice(Object.entries(refKinds),"素材用途");kind.id="asset-kind";kind.value=libraryImportDraft?.kind||"character";kind.onchange=()=>{libraryImportDraft={...(libraryImportDraft||{}),kind:kind.value};};f.append(kind);
  const importButton=button("选择文件并导入",()=>{const data={asset_id:$("asset-id").value.trim(),name:$("asset-name").value,description:$("asset-description").value,kind:kind.value};if(!/^[A-Za-z0-9_-]{1,64}$/.test(data.asset_id)){error("请填写有效素材 ID");return;}$("reference-file").onchange=async e=>{const file=e.target.files[0];if(!file)return;try{await uploadLibrary(file,data);toast("参考素材已保存为新版本");}catch(ex){error(ex.message);}finally{e.target.value="";}};$("reference-file").click();});importButton.disabled=state.busy;f.append(importButton);
  const eligible=state.shots.filter(s=>s.image&&!s.stale);if(eligible.length){const select=choice(eligible.map(s=>[s.shot_id,`镜头 ${s.index} · ${s.framing}`]),"收录已有关键帧");f.append(select);const b=button("收录所选画面",()=>perform("asset-from-shot",{shot_id:select.value,asset_id:$("asset-id").value.trim(),name:$("asset-name").value,description:$("asset-description").value,kind:kind.value},"关键帧已保存为参考素材"));b.disabled=state.busy;f.append(b);}detail.append(f,el("p",state.project?.production_mode==="cloud"?"云端镜头可使用关键帧参考图，不支持额外视频参考。音频素材可在配音页单独选择。":"缺少参考编辑 / Ref2VA 模型时，素材库可继续使用，生成路线会说明缺少项。音频参考和口型同步尚未接入。","detail-note"));
}
function renderVideoQuality(){const s=shot(),q=s?.video_quality,target=$("video-quality-review");target.hidden=!q;const key=JSON.stringify([s?.shot_id,q,state.busy]);if(key===videoQualityKey)return;videoQualityKey=key;if(!q)return;const open=target.open;target.replaceChildren(el("summary","视频抽帧检查 · "+qualityLabels[q.status]),el("p",q.note||"按配置采样首尾与风险区域；仅覆盖实际输入帧，声音与口型未检查。","muted"));target.open=open||q.status==="needs_review";const candidates=el("div",undefined,"quality-candidates");for(const c of q.candidates){const f=el("figure");if(c.video){const v=el("video");v.controls=true;v.preload="metadata";v.src=c.video;v.setAttribute("aria-label",c.label);f.append(v);}f.append(el("figcaption",c.label+(c.job_id===q.selected_job&&["passed","accepted_manual"].includes(q.status)?" · 已采用":"")));if(c.verdict){f.append(el("p",c.verdict.summary));for(const i of c.verdict.issues)f.append(el("p",`${i.at_seconds}秒 · ${i.evidence}；要求：${i.expected}`));}if(c.job_id!==q.selected_job||q.status==="needs_review"){const b=button("采用"+c.label,()=>perform("approve-video",{shot_id:s.shot_id,run_id:q.run_id,job_id:c.job_id},"视频候选已采用"));b.disabled=state.busy||!c.video;f.append(b);}candidates.append(f);}target.append(candidates);if(q.status==="accepted_manual"){const b=button("继续制作",()=>start("make",{},true),"primary");b.disabled=state.busy;target.append(b);}}
function buildAudioTracks(){const items=(state.library||[]).filter(i=>i.media_type==="audio");const group=el("section",undefined,"settings-group");group.append(el("h2","独立环境音与配乐"),el("p","从参考素材库导入音频后，在这里选中整集音轨。对白继续使用 CosyVoice。音轨在导出目录分别保留。","muted"));for(const i of items){const label=el("label",undefined,"check"),input=el("input");input.type="checkbox";input.dataset.audioRef=refKey(i);input.checked=(state.audio_tracks||[]).some(r=>refKey(r)===refKey(i));input.disabled=state.busy;label.append(input,el("span",`${refKinds[i.kind]} · ${i.name||i.asset_id} v${i.version}`));group.append(label);}if(items.length){const b=button("保存整集音轨",()=>perform("audio-tracks",{tracks:[...group.querySelectorAll("input:checked")].map(i=>asRef(libraryItem(i.dataset.audioRef)))},"整集音轨已保存"));b.disabled=state.busy;group.append(b);}else group.append(button("导入音效 / 配乐",()=>{libraryMode=true;changeView("characters");}));$("section-body").append(group);}
