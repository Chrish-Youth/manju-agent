/* User decisions live in the desk, separate from task diagnostics. */
"use strict";
let humanReviewSelected="",humanReviewKey="",humanReviewSending=false;
const humanReviewNotes=new Map(),humanReviewReasons=new Map();
const humanReviewMarked=new Set();
const humanStageLabels={image:"关键帧",tail:"尾帧",video:"动态视频",upscale:"放大视频",clip:"镜头片段",export:"成片中的本镜"};
async function openHumanReview(shotId,reviewId){
  const items=state.human_reviews||[];
  const item=(reviewId&&items.find(v=>v.review_id===reviewId))||items.find(v=>v.shot_id===shotId)||items.find(v=>v.status==="pending"&&v.can_decide)||items.find(v=>v.status==="pending")||items[0];
  humanReviewSelected=item?.review_id||item?.shot_id||"";humanReviewKey="";
  await changeView("review");
}
function humanReviewIssue(parent,issue,video,start){
  const row=el("section",undefined,"human-issue");row.append(el("h3",issue.title));
  const target=[issue.character_id,issue.prop_id].filter(Boolean);
  if(target.length)row.append(el("p","问题对象："+target.join("、")));
  if(video&&Number.isFinite(issue.at_seconds)){
    const range=String(issue.at_seconds)+(issue.end_seconds!=null?" – "+issue.end_seconds:"");
    row.append(button("定位镜头内 "+range+" 秒",()=>{video.pause();video.currentTime=start+issue.at_seconds;}));
  }
  if(issue.expected)row.append(el("p","分镜要求："+issue.expected));
  if(issue.evidence)row.append(el("p","模型看到："+issue.evidence));
  parent.append(row);
}
const reworkLabels={identity_mismatch:"身份不符",missing_subject:"人物缺失",wrong_state:"人物或服装状态错误",
  wrong_scene_prop:"场景或道具错误",motion_drift:"动作或衔接问题",distortion:"画面畸变",crop:"只调整剪辑裁剪",
  unclear:"证据不清",prompt_conflict:"分镜要求冲突",other:"其他"};
function reasonFields(parent,item,onChange){
  const key=item.review_id,values=humanReviewReasons.get(key)||{...item.suggested_reason};
  const details=el("details",undefined,"inline-report");
  details.append(el("summary","退回原因与位置（可选）"));
  function field(name,text,options,placeholder){
    const label=el("label"),input=el(options?"select":"input");input.id="rework-"+name;
    if(options)for(const [value,title] of options){const option=el("option",title);option.value=value;input.append(option);}
    if(placeholder)input.placeholder=placeholder;
    input.value=values[name]??"";input.disabled=state.busy||humanReviewSending;
    input.oninput=()=>{values[name]=input.value.trim();humanReviewReasons.set(key,values);onChange();};
    label.append(el("span",text),input);details.append(label);
  }
  field("code","原因",[["","未指定"],...Object.entries(reworkLabels).filter(([k])=>k!=="crop"||item.crop_media)]);
  if(item.review_objects?.length)field("object_id","对象",[["","未指定"],...item.review_objects.map(id=>[id,id])]);
  if(item.crop_media)details.append(el("p","展开未裁剪原片可暂停并框选要保留的区域，也可在此填写坐标。","muted"));
  field("region","画面区域（左、上、右、下，0 到 1）",null,"0.1, 0.2, 0.6, 0.9");
  if(item.review_duration){
    field("at_seconds","镜头内起点（秒）",null,`0 到 ${item.review_duration}`);
    field("end_seconds","结束（秒，可留空）",null,"与起点相同");
  }
  if(item.suggested_reason)details.append(el("p","已带入本次审片定位，可按实际观察修正。","muted"));
  details.append(el("p","对象、区域和时间用于返工复审。审核备注仅留档。","muted"));
  parent.append(details);
}
function reasonData(values){
  if(!values||!Object.values(values).some(Boolean))return;
  const reason={code:values.code||"other"};
  if(values.object_id)reason.object_id=values.object_id;
  if(values.region)reason.region=values.region.split(/\s*[,，、]\s*|\s+/).map(v=>v?Number(v):null);
  for(const key of ["at_seconds","end_seconds"])if(values[key]!==undefined&&values[key]!=="")reason[key]=Number(values[key]);
  return reason;
}
function cropSource(item){
  const source=el("details",undefined,"inline-report"),video=el("video");
  video.controls=true;video.preload="metadata";video.className="human-review-media";video.src=item.crop_media;
  source.append(el("summary","对照未裁剪原片"));
  if(!item.can_decide){source.append(video);return source;}
  const canvas=el("canvas",undefined,"review-selection"),hint=el("p","暂停后拖动框选要保留的区域，提交前可重新选择。","muted");
  canvas.hidden=true;
  let start;
  const mark=button("暂停并框选",()=>{
    if(!canvas.hidden){
      canvas.hidden=true;video.hidden=false;mark.textContent="暂停并框选";start=null;return;
    }
    if(video.readyState<2)return error("请先播放原片到要保留的位置。");
    if(video.currentTime>item.review_duration)return error("所选时间超出本镜实际使用的片段。");
    video.pause();canvas.width=video.videoWidth;canvas.height=video.videoHeight;
    video.hidden=true;canvas.hidden=false;mark.textContent="返回原片";draw();
    canvas.scrollIntoView({block:"nearest"});
  });
  const point=e=>{
    const rect=canvas.getBoundingClientRect();
    return [(e.clientX-rect.left)/rect.width,(e.clientY-rect.top)/rect.height].map(v=>Math.min(1,Math.max(0,v)));
  };
  function draw(end){
    const ctx=canvas.getContext("2d"),w=canvas.width,h=canvas.height;
    ctx.drawImage(video,0,0,w,h);
    if(start&&end){
      ctx.strokeStyle="#ff982e";ctx.lineWidth=Math.max(2,w/320);
      ctx.strokeRect(start[0]*w,start[1]*h,(end[0]-start[0])*w,(end[1]-start[1])*h);
    }
  }
  canvas.onpointerdown=e=>{
    if(e.button||!e.isPrimary||state.busy||humanReviewSending)return;
    canvas.setPointerCapture(e.pointerId);start=point(e);draw();
  };
  canvas.onpointermove=e=>{if(start&&e.isPrimary)draw(point(e));};
  canvas.onpointercancel=()=>{start=null;draw();};
  canvas.onpointerup=e=>{
    if(!start||!e.isPrimary)return;
    const end=point(e);draw(end);
    const box=[Math.min(start[0],end[0]),Math.min(start[1],end[1]),
               Math.max(start[0],end[0]),Math.max(start[1],end[1])].map(v=>Number(v.toFixed(5)));
    start=null;
    if(box[0]===box[2]||box[1]===box[3])return error("请拖动选择有效区域。");
    const data={code:"crop",region:box.join(", "),at_seconds:String(video.currentTime),end_seconds:""};
    for(const [key,value] of Object.entries(data)){
      const field=$("rework-"+key);field.value=value;field.oninput();
    }
    $("rework-code").closest("details").open=true;
    $("rework-region").scrollIntoView({block:"nearest"});
    hint.textContent="已填写保留区域和镜头内时间。确认后点击“不通过”安排移框。";
  };
  source.append(hint,mark,video,canvas);
  return source;
}
async function editRejectedTail(item,action){
  if(state.busy||humanReviewSending)return;
  const index=state.shots.findIndex(s=>s.shot_id===item.shot_id);
  if(index<0)return error("镜头已变更，请刷新。");
  await changeView("storyboard");
  await selectShot(index);
  if(view!=="storyboard"||shot()?.shot_id!==item.shot_id)return;
  $("generation-controls").open=true;
  const choice=$("end-frame-choice");
  if(action==="clear"){
    inspectorKey="";
    if(!await perform("edit",{shot_id:item.shot_id,end_frame:null},"已解除绑定，请填写尾帧要求或选择新图"))return;
    $("end-frame-prompt").focus();
  }else if(action==="prompt")$("end-frame-prompt").focus();
  else if(action==="upload")$("upload-end-frame").click();
  else choice.focus();
}
async function submitHumanReview(item,decision,preview=false){
  if(humanReviewMarked.size||!item.can_decide)return;
  await sendHumanReviews([item],decision,preview);
}
async function sendHumanReviews(items,decision,preview=false){
  if(humanReviewSending||state.busy||!items.length||items.some(v=>!v.can_decide)||(decision==="pass"&&items.length!==1))return;
  const reviews=items.map(item=>{
    const request={review_id:item.review_id,note:humanReviewNotes.get(item.review_id)??item.note??""};
    const reason=decision==="reject"&&reasonData(humanReviewReasons.get(item.review_id)||item.suggested_reason);
    if(reason)request.reason=reason;
    return request;
  });
  humanReviewSending=true;humanReviewKey="";renderHumanReview();
  try{
    await api("human-review",reviews.length===1?{decision,...reviews[0]}:{decision,reviews});
    for(const {review_id} of reviews){humanReviewMarked.delete(review_id);humanReviewNotes.delete(review_id);humanReviewReasons.delete(review_id);}
    await refresh();
    const next=(state.human_reviews||[]).find(v=>v.status==="pending"&&v.can_decide);
    if(next)humanReviewSelected=next.review_id;
    const replace=state.human_reviews?.find(v=>v.status==="rejected"&&v.redo_stage==="replace_tail");
    if(!next&&replace)humanReviewSelected=replace.review_id||replace.shot_id;
    if(preview&&!next&&!replace)await openResumePreview();
    toast(decision==="pass"?"人工通过已保存":replace?"退回已记录，请更换尾帧":`已将 ${reviews.length} 个镜头排入重做，继续制作时统一执行`);
  }catch(e){error(e.message);}
  finally{humanReviewSending=false;humanReviewKey="";renderHumanReview();}
}
function renderHumanReview(){
  const items=state.human_reviews||[],pending=items.filter(v=>v.status==="pending");
  const selectable=pending.filter(v=>v.can_decide);
  for(const id of humanReviewMarked)if(!selectable.some(v=>v.review_id===id))humanReviewMarked.delete(id);
  const key=JSON.stringify([state.project_id,items,humanReviewSelected,state.busy,humanReviewSending,state.phase,state.review_stale_reason]);
  if(key===humanReviewKey&&$("section-body").dataset.view==="review")return;
  humanReviewKey=key;
  $("section-title").textContent="人工审片";
  const rejected=items.filter(v=>v.status==="rejected").length;
  const replacements=items.filter(v=>v.status==="rejected"&&v.redo_stage==="replace_tail").length;
  const warnings=pending.filter(v=>v.category==="delivery_warning").length;
  const other=pending.length-selectable.length-warnings;
  $("section-description").textContent=`${selectable.length} 个待审核 · ${rejected-replacements} 个待重做${replacements?` · ${replacements} 个待更换尾帧`:""} · ${items.length-pending.length-rejected} 个已通过`+(warnings?` · ${warnings} 项待复看`:"")+(other?` · ${other} 个需要处理`:"");
  const body=$("section-body"),actions=$("section-actions");
  body.replaceChildren();actions.replaceChildren();body.dataset.view="review";
  const resume=button(state.repair_batch?"核对并继续返工":"继续制作",()=>state.repair_batch?openRepairBatch():items.length?openResumePreview():showPanel("tasks"),"primary");
  const batch=button("",()=>sendHumanReviews(selectable.filter(v=>humanReviewMarked.has(v.review_id)),"reject"));
  actions.append(button("返回分镜",()=>changeView("storyboard")));
  if(selectable.length>1||humanReviewMarked.size)actions.append(batch);
  if(!warnings||warnings!==items.length)actions.append(resume);
  else if(state.output)actions.append(button("播放成片",()=>changeView("film")));
  for(const b of actions.querySelectorAll("button"))b.disabled=state.busy||humanReviewSending;
  if(!items.length){
    const rejected=state.phase.includes("人工不通过");
    emptySection(rejected?"不通过已记录，本镜等待重做":"当前没有待审核镜头",state.review_stale_reason||"请在任务详情查看当前项目的处理方式。",()=>showPanel("tasks"),"查看任务");
    detailHeading("人工审核", "通过与不通过分别留存记录，不改写模型原结论。");return;
  }
  let item=items.find(v=>(v.review_id||v.shot_id)===humanReviewSelected)||pending[0]||items[0];
  humanReviewSelected=item.review_id||item.shot_id;
  const layout=el("div",undefined,"human-review-layout"),list=el("nav",undefined,"human-review-list");list.setAttribute("aria-label","待审核镜头");
  for(const entry of items){
    const row=button("",()=>{humanReviewSelected=entry.review_id||entry.shot_id;humanReviewKey="";renderHumanReview();},"human-review-row");
    row.append(el("strong",`镜头 ${String(entry.index).padStart(2,"0")}`),el("span",humanStageLabels[entry.stage]||"生成问题"),el("small",entry.category==="delivery_warning"?"待复看":entry.status==="passed"?"人工已通过":entry.status==="rejected"?(entry.redo_stage==="replace_tail"?"待更换尾帧":"已排入重做"):entry.can_decide?"待审核":"需处理"));
    selectedRow(row,row&&entry===item);list.append(row);
    if((selectable.length>1||humanReviewMarked.size)&&selectable.includes(entry)){
      const label=el("label",undefined,"check"),box=el("input");
      box.type="checkbox";box.checked=humanReviewMarked.has(entry.review_id);box.disabled=state.busy||humanReviewSending;
      box.setAttribute("aria-label",`选择镜头 ${entry.index} 重做`);
      box.onchange=()=>{if(box.checked)humanReviewMarked.add(entry.review_id);else humanReviewMarked.delete(entry.review_id);updateActions();};
      label.append(box,el("strong","选入重做"));list.append(label);
    }
  }
  const content=el("div",undefined,"human-review-content");
  if(item.category==="delivery_warning"){
    const index=state.shots.findIndex(s=>s.shot_id===item.shot_id),shot=state.shots[index];
    const video=shot?.clip&&!["image","identity","outfit"].includes(item.stage);
    const src=video?shot.clip:shot?.image;
    content.append(el("h2",`镜头 ${item.index} · ${humanStageLabels[item.stage]||"角色定妆"}`),el("p",item.action,"muted"));
    let player;
    if(src){
      const asset=el(video?"video":"img");asset.className="human-review-media";asset.src=src;
      if(video){asset.controls=true;player=asset;}else asset.alt="本镜关键帧";
      content.append(asset);
    }
    layout.append(list,content);body.append(layout);
    const detail=detailHeading("待复看");
    detail.append(el("p",warningText({severity:item.severity,summary:item.problem}),"notice"),el("p",item.disabled_reason,"muted"));
    for(const issue of item.issues)humanReviewIssue(detail,issue,player,0);
    if(shot)detail.append(button("在分镜中查看",async()=>{await selectShot(index,false);await changeView("storyboard");}));
    return;
  }
  content.append(el("h2",`镜头 ${String(item.index).padStart(2,"0")} · ${humanStageLabels[item.stage]||"生成问题"}`),el("p",item.action,"muted"));
  const comparison=el("div",undefined,"human-comparison"),candidate=el("figure");candidate.append(el("figcaption",state.repair_batch?"返工前原片 · 未通过，仅供核对":item.status==="rejected"?"已拒绝的原版本":item.status==="passed"?"人工通过的版本":"当前待审版本"));
  let player;
  if(item.media){
    const video=!['image','tail'].includes(item.stage),media=el(video?"video":"img");media.src=item.media;
    if(video){
      player=media;media.controls=true;media.preload="metadata";
      const issue=item.issues.find(v=>Number.isFinite(v.at_seconds));
      const at=(item.review_start||0)+(issue?.at_seconds||0);
      if(at>0)media.onloadedmetadata=()=>{media.currentTime=at;};
    }else media.alt="当前待审核画面";
    media.className="human-review-media";candidate.append(media);
  }else candidate.append(el("p",item.disabled_reason||"还没有可审核画面，需先完成生成。","notice"));
  comparison.append(candidate);
  const refs=item.references||[];
  if(refs.length){
    const reference=el("figure"),caption=el("figcaption",refs[0].label),image=el("img");image.src=refs[0].url;image.alt=refs[0].label;image.className="human-review-media";reference.append(caption,image);comparison.append(reference);
    if(refs.length>1){const choices=el("div",undefined,"human-reference-choices");for(const ref of refs){const b=button(ref.label,()=>{image.src=ref.url;image.alt=ref.label;caption.textContent=ref.label;});choices.append(b);}reference.append(choices);}
  }
  content.append(comparison,el("p","人工决定只对应当前文件与基准版本。换图、换装或修改本镜要求后，需要重新审核。","muted"));
  if(item.crop_media)content.append(cropSource(item));
  if(state.repair_batch)content.append(el("p","待自动返工，无需人工通过。新成片仍需逐镜复审。","notice"));
  else if(item.stage==="export")content.append(el("p","此处审核当前成片中的片段。重做任一镜头并重新合成后，新成片仍会逐镜审核。","notice"));
  layout.append(list,content);body.append(layout);
  const active=list.querySelector?.(".human-review-row.selected");
  if(active)list.scrollTop=Math.max(0,active.offsetTop-list.clientHeight/2);
  const detail=detailHeading("审核决定"),status=item.status==="passed"?"人工已通过":item.status==="rejected"?"人工不通过":"等待你的判断";
  detail.append(el("p",status,"human-review-status"));
  if(item.location_warning)detail.append(el("p","原位置无法预填。"+item.location_warning,"notice"));
  if(item.problem)detail.append(el("h3",state.repair_batch?"上次暂停原因":"待处理原因"),el("p",item.problem));
  if(item.issues.length){detail.append(el("h3","模型指出的问题"));for(const issue of item.issues)humanReviewIssue(detail,issue,player,item.review_start||0);}
  if(item.model_summary){const raw=el("details",undefined,"inline-report");raw.append(el("summary","查看模型原结论"),el("p",item.model_summary));for(const issue of item.issues)if(issue.model_expected)raw.append(el("p",issue.model_expected));detail.append(raw);}
  if(!item.can_decide)detail.append(el("p",item.disabled_reason,"notice"));
  if(item.reason){
    const r=item.reason,info=[r.object_id,r.region?.join(", "),r.at_seconds!=null?r.at_seconds+" – "+(r.end_seconds??r.at_seconds)+" 秒":""];
    detail.append(el("h3","人工退回原因"),el("p",[reworkLabels[r.code],...info].filter(Boolean).join(" · ")));
  }
  const label=el("label",undefined,"human-review-note"),note=el("textarea");label.append(el("span","审核备注（可选）"));note.maxLength=1000;note.rows=3;note.value=humanReviewNotes.get(item.review_id)??item.note??"";note.placeholder="可写明通过或不通过的原因，随本次决定留存。";note.oninput=()=>humanReviewNotes.set(item.review_id,note.value);label.append(note);detail.append(label);
  const guidance=el("p",undefined,"muted");
  if(item.can_decide)reasonFields(detail,item,updateScope);
  const decision=el("div",undefined,"human-review-decision"),preview=el("input");
  preview.type="checkbox";preview.id="save-and-continue";
  const pass=button("通过",()=>submitHumanReview(item,"pass",preview.checked),"primary");
  const reject=button("不通过",()=>submitHumanReview(item,"reject",preview.checked));
  function updateActions(){
    const count=humanReviewMarked.size,busy=state.busy||humanReviewSending;
    batch.textContent=count?`不通过并排入重做 (${count})`:"批量不通过";
    batch.disabled=busy||!count;
    resume.disabled=busy||count>0||(pending.length>0&&!state.repair_batch)||items.some(v=>v.status==="rejected"&&v.redo_stage==="replace_tail");
    preview.disabled=busy||count>0;
    note.disabled=busy||!item.can_decide;
    pass.disabled=reject.disabled=!item.can_decide||busy||count>0;
    if(item.status==="passed")pass.disabled=true;
  }
  updateActions();
  pass.id="human-review-pass";reject.id="human-review-reject";
  function updateScope(){
    const scope={replace_tail:"请更换上传尾帧，首帧保持不变。",tail:"仅重做尾帧并重检相关下游。",
      video:"重做本镜视频，保留有效关键帧。",upscale:"仅重做视频放大，保留有效原片。",
      clip:"只调整剪辑裁剪，保留原片和时长，重新审核片段。"};
    const route=humanReviewReasons.get(item.review_id)?.code==="crop"?"clip":item.redo_stage;
    guidance.textContent="通过将人工采用当前画面版本。\n不通过会保留原版，"+(scope[route]||"仅此镜头排入重做。")+"\n本次不确认配音内容与口型。";
  }
  updateScope();
  if(item.can_decide&&pending.length===1&&pending[0]===item){
    const label=el("label",undefined,"check recovery-confirm");
    label.append(preview,el("span","保存并继续（先预览本集任务）"));decision.append(label);
  }
  if(!item.can_decide){
    if(item.redo_stage==="replace_tail"){
      for(const [action,title] of [["select","重新选择尾帧"],["upload","上传新尾帧"],["clear","解除尾帧绑定"]]){
        const edit=button(title,()=>editRejectedTail(item,action));edit.disabled=state.busy||humanReviewSending;
        decision.append(edit);
      }
    }
    decision.append(button(item.status==="rejected"?"查看任务和预算":"查看处理方式",()=>showPanel("tasks")));
  }else decision.append(pass,reject,guidance);
  $("section-inspector").append(decision);
}
