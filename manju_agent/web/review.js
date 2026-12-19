/* User decisions live in the desk, separate from task diagnostics. */
"use strict";
let humanReviewSelected="",humanReviewKey="",humanReviewSending=false;
const humanReviewNotes=new Map();
const humanReviewMarked=new Set();
const humanStageLabels={image:"关键帧",tail:"尾帧",video:"动态视频",upscale:"放大视频",clip:"镜头片段",export:"成片中的本镜"};
async function openHumanReview(shotId){
  const items=state.human_reviews||[];
  const item=items.find(v=>v.shot_id===shotId)||items.find(v=>v.status==="pending"&&v.can_decide)||items.find(v=>v.status==="pending")||items[0];
  humanReviewSelected=item?.review_id||item?.shot_id||"";humanReviewKey="";
  await changeView("review");
}
function humanReviewIssue(parent,issue){
  const row=el("section",undefined,"human-issue");row.append(el("h3",issue.title));
  if(issue.expected)row.append(el("p","分镜要求："+issue.expected));
  if(issue.evidence)row.append(el("p","模型看到："+issue.evidence));
  parent.append(row);
}
async function submitHumanReview(item,decision){
  if(humanReviewMarked.size||!item.can_decide)return;
  await sendHumanReviews([item],decision);
}
async function sendHumanReviews(items,decision){
  if(humanReviewSending||state.busy||!items.length||items.some(v=>!v.can_decide)||(decision==="pass"&&items.length!==1))return;
  const reviews=items.map(item=>({review_id:item.review_id,note:humanReviewNotes.get(item.review_id)??item.note??""}));
  humanReviewSending=true;humanReviewKey="";renderHumanReview();
  try{
    await api("human-review",reviews.length===1?{decision,...reviews[0]}:{decision,reviews});
    for(const {review_id} of reviews){humanReviewMarked.delete(review_id);humanReviewNotes.delete(review_id);}
    await refresh();
    const next=(state.human_reviews||[]).find(v=>v.status==="pending"&&v.can_decide);
    if(next)humanReviewSelected=next.review_id;
    toast(decision==="pass"?"人工通过已保存":`已将 ${reviews.length} 个镜头排入重做，继续制作时统一执行`);
  }catch(e){error(e.message);}
  finally{humanReviewSending=false;humanReviewKey="";renderHumanReview();}
}
function renderHumanReview(){
  const items=state.human_reviews||[],pending=items.filter(v=>v.status==="pending");
  const selectable=pending.filter(v=>v.can_decide);
  for(const id of humanReviewMarked)if(!selectable.some(v=>v.review_id===id))humanReviewMarked.delete(id);
  const key=JSON.stringify([state.project_id,items,humanReviewSelected,state.busy,humanReviewSending,state.phase]);
  if(key===humanReviewKey&&$("section-body").dataset.view==="review")return;
  humanReviewKey=key;
  $("section-title").textContent="人工审片";
  const rejected=items.filter(v=>v.status==="rejected").length;
  $("section-description").textContent=`${selectable.length} 个待审核 · ${rejected} 个待重做 · ${items.length-pending.length-rejected} 个已通过`+(pending.length>selectable.length?` · ${pending.length-selectable.length} 个需要处理`:"");
  const body=$("section-body"),actions=$("section-actions");
  body.replaceChildren();actions.replaceChildren();body.dataset.view="review";
  const resume=button("继续制作",()=>start("make"),"primary");
  const batch=button("",()=>sendHumanReviews(selectable.filter(v=>humanReviewMarked.has(v.review_id)),"reject"));
  actions.append(button("返回分镜",()=>changeView("storyboard")));
  if(selectable.length>1||humanReviewMarked.size)actions.append(batch);
  actions.append(resume);
  for(const b of actions.querySelectorAll("button"))b.disabled=state.busy||humanReviewSending;
  if(!items.length){
    const rejected=state.phase.includes("人工不通过");
    emptySection(rejected?"不通过已记录，本镜等待重做":"当前没有待审核镜头",rejected?"点击继续制作，只更新本镜相关素材；其他有效素材复用。":"如果已处理完所有镜头，可继续制作。任务日志仍在页脚的任务详情中。",()=>start("make"),"继续制作");
    detailHeading("人工审核", "通过与不通过分别留存记录，不改写模型原结论。");return;
  }
  let item=items.find(v=>(v.review_id||v.shot_id)===humanReviewSelected)||pending[0]||items[0];
  humanReviewSelected=item.review_id||item.shot_id;
  const layout=el("div",undefined,"human-review-layout"),list=el("nav",undefined,"human-review-list");list.setAttribute("aria-label","待审核镜头");
  for(const entry of items){
    const row=button("",()=>{humanReviewSelected=entry.review_id||entry.shot_id;humanReviewKey="";renderHumanReview();},"human-review-row");
    row.append(el("strong",`镜头 ${String(entry.index).padStart(2,"0")}`),el("span",humanStageLabels[entry.stage]||"生成问题"),el("small",entry.status==="passed"?"人工已通过":entry.status==="rejected"?"已排入重做":entry.can_decide?"待审核":"需处理"));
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
  content.append(el("h2",`镜头 ${String(item.index).padStart(2,"0")} · ${humanStageLabels[item.stage]||"生成问题"}`),el("p",item.action,"muted"));
  const comparison=el("div",undefined,"human-comparison"),candidate=el("figure");candidate.append(el("figcaption",item.status==="rejected"?"已拒绝的原版本":item.status==="passed"?"人工通过的版本":"当前待审版本"));
  if(item.media){
    const video=!['image','tail'].includes(item.stage),media=el(video?"video":"img");media.src=item.media;
    if(video){media.controls=true;media.preload="metadata";}else media.alt="当前待审核画面";
    media.className="human-review-media";candidate.append(media);
  }else candidate.append(el("p",item.disabled_reason||"还没有可审核画面，需先完成生成。","notice"));
  comparison.append(candidate);
  const refs=item.references||[];
  if(refs.length){
    const reference=el("figure"),caption=el("figcaption",refs[0].label),image=el("img");image.src=refs[0].url;image.alt=refs[0].label;image.className="human-review-media";reference.append(caption,image);comparison.append(reference);
    if(refs.length>1){const choices=el("div",undefined,"human-reference-choices");for(const ref of refs){const b=button(ref.label,()=>{image.src=ref.url;image.alt=ref.label;caption.textContent=ref.label;});choices.append(b);}reference.append(choices);}
  }
  content.append(comparison,el("p","人工决定只对应当前文件与基准版本。换图、换装或修改本镜要求后，需要重新审核。","muted"));
  if(item.stage==="export")content.append(el("p","此处审核当前成片中的片段。重做任一镜头并重新合成后，新成片仍会逐镜审核。","notice"));
  layout.append(list,content);body.append(layout);
  const active=list.querySelector?.(".human-review-row.selected");
  if(active)list.scrollTop=Math.max(0,active.offsetTop-list.clientHeight/2);
  const detail=detailHeading("审核决定"),status=item.status==="passed"?"人工已通过":item.status==="rejected"?"人工不通过":"等待你的判断";
  detail.append(el("p",status,"human-review-status"));
  if(item.problem)detail.append(el("h3","待处理原因"),el("p",item.problem));
  if(item.issues.length){detail.append(el("h3","模型指出的问题"));for(const issue of item.issues)humanReviewIssue(detail,issue);}
  if(item.model_summary){const raw=el("details",undefined,"inline-report");raw.append(el("summary","查看模型原结论"),el("p",item.model_summary));for(const issue of item.issues)if(issue.model_expected)raw.append(el("p",issue.model_expected));detail.append(raw);}
  if(!item.can_decide)detail.append(el("p",item.disabled_reason,"notice"));
  const label=el("label",undefined,"human-review-note"),note=el("textarea");label.append(el("span","审核备注（可选）"));note.maxLength=1000;note.rows=3;note.value=humanReviewNotes.get(item.review_id)??item.note??"";note.placeholder="可写明通过或不通过的原因，随本次决定留存。";note.oninput=()=>humanReviewNotes.set(item.review_id,note.value);label.append(note);detail.append(label);
  const decision=el("div",undefined,"human-review-decision"),pass=button("通过",()=>submitHumanReview(item,"pass"),"primary"),reject=button("不通过",()=>submitHumanReview(item,"reject"));
  function updateActions(){
    const count=humanReviewMarked.size,busy=state.busy||humanReviewSending;
    batch.textContent=count?`不通过并排入重做 (${count})`:"批量不通过";
    batch.disabled=busy||!count;
    resume.disabled=busy||count>0;
    note.disabled=busy||!item.can_decide;
    pass.disabled=reject.disabled=!item.can_decide||busy||count>0;
    if(item.status==="passed")pass.disabled=true;
  }
  updateActions();
  pass.id="human-review-pass";reject.id="human-review-reject";
  const scope=item.redo_stage==="video"?"重做本镜视频，保留有效关键帧。":item.redo_stage==="upscale"?"仅重做视频放大，保留有效原片。":"仅此镜头排入重做。";
  decision.append(pass,reject,el("p","通过将人工采用当前画面版本。\n不通过会保留原版，"+scope+"\n本次不确认配音内容与口型。","muted"));
  $("section-inspector").append(decision);
}
