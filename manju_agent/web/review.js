/* User decisions live in the desk, separate from task diagnostics. */
"use strict";
let humanReviewSelected="",humanReviewKey="",humanReviewSending=false;
const humanReviewNotes=new Map();
const humanStageLabels={image:"关键帧",tail:"尾帧",video:"动态视频",upscale:"放大视频",clip:"镜头片段",export:"成片中的本镜"};
async function openHumanReview(shotId){
  const items=state.human_reviews||[];
  const item=items.find(v=>v.shot_id===shotId)||items.find(v=>v.status==="pending")||items[0];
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
  if(humanReviewSending||state.busy||!item.can_decide)return;
  humanReviewSending=true;humanReviewKey="";renderHumanReview();
  try{
    await api("human-review",{review_id:item.review_id,decision,note:humanReviewNotes.get(item.review_id)||""});
    await refresh();
    const next=(state.human_reviews||[]).find(v=>v.status==="pending"&&v.review_id!==item.review_id);
    if(next)humanReviewSelected=next.review_id;
    toast(decision==="pass"?"人工通过已保存，可继续制作":"已记录不通过；仅此镜头待重做，尚未派发生成");
  }catch(e){error(e.message);}
  finally{humanReviewSending=false;humanReviewKey="";renderHumanReview();}
}
function renderHumanReview(){
  const items=state.human_reviews||[],pending=items.filter(v=>v.status==="pending");
  const key=JSON.stringify([state.project_id,items,humanReviewSelected,state.busy,humanReviewSending,state.phase]);
  if(key===humanReviewKey&&$("section-body").dataset.view==="review")return;
  humanReviewKey=key;
  $("section-title").textContent="人工审片";
  $("section-description").textContent=`${pending.length} 个待审核 · ${items.length-pending.length} 个已处理。看画面、对照基准，再选择通过或不通过。`;
  const body=$("section-body"),actions=$("section-actions");
  body.replaceChildren();actions.replaceChildren();body.dataset.view="review";
  actions.append(button("返回分镜",()=>changeView("storyboard")),button("继续制作",()=>start("make"),"primary"));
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
    row.append(el("strong",`镜头 ${String(entry.index).padStart(2,"0")}`),el("span",humanStageLabels[entry.stage]||"生成问题"),el("small",entry.status==="passed"?"人工已通过":entry.status==="rejected"?"人工不通过":"待审核"));
    selectedRow(row,row&&entry===item);list.append(row);
  }
  const content=el("div",undefined,"human-review-content");
  content.append(el("h2",`镜头 ${String(item.index).padStart(2,"0")} · ${humanStageLabels[item.stage]||"生成问题"}`),el("p",item.action,"muted"));
  const comparison=el("div",undefined,"human-comparison"),candidate=el("figure");candidate.append(el("figcaption","当前待审版本"));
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
  layout.append(list,content);body.append(layout);
  const detail=detailHeading("审核决定"),status=item.status==="passed"?"人工已通过":item.status==="rejected"?"人工不通过":"等待你的判断";
  detail.append(el("p",status,"human-review-status"));
  if(item.issues.length){detail.append(el("h3","模型指出的问题"));for(const issue of item.issues)humanReviewIssue(detail,issue);}
  else detail.append(el("h3","待处理原因"),el("p",item.problem));
  if(item.model_summary){const raw=el("details",undefined,"inline-report");raw.append(el("summary","查看模型原结论"),el("p",item.model_summary));for(const issue of item.issues)if(issue.model_expected)raw.append(el("p",issue.model_expected));detail.append(raw);}
  if(!item.can_decide)detail.append(el("p",item.disabled_reason,"notice"));
  const label=el("label",undefined,"human-review-note"),note=el("textarea");label.append(el("span","审核备注（可选）"));note.maxLength=1000;note.rows=3;note.value=humanReviewNotes.get(item.review_id)??item.note??"";note.placeholder="可写明通过或不通过的原因，随本次决定留存。";note.oninput=()=>humanReviewNotes.set(item.review_id,note.value);label.append(note);detail.append(label);
  const decision=el("div",undefined,"human-review-decision"),pass=button("通过",()=>submitHumanReview(item,"pass"),"primary"),reject=button("不通过",()=>submitHumanReview(item,"reject"));
  pass.disabled=reject.disabled=!item.can_decide||state.busy||humanReviewSending;
  if(item.status==="passed")pass.disabled=true;
  pass.id="human-review-pass";reject.id="human-review-reject";
  decision.append(pass,reject,el("p","通过：人工采用当前画面版本。\n不通过：保留原版，仅此镜头排入重做。\n本次不确认配音内容与口型。","muted"));
  $("section-inspector").append(decision);
}
