/* Keyframe review is an inline part of the approved director inspector. */
let qualityKey="",qualityPreview=null;
const qualityLabels={checking:"正在检查",passed:"检查通过",needs_review:"待确认",accepted_manual:"人工采用"};
function renderQuality(){
  const s=shot(),q=s?.quality,enabled=state.settings.quality.enabled,target=$("quality-review");
  const key=JSON.stringify([state.project_id,s?.shot_id,q,s?.director_assessment,state.production_strategy,enabled,state.busy,dirty]);if(key===qualityKey)return;qualityKey=key;
  const wasOpen=target.open;target.replaceChildren();target.hidden=!s;
  if(s?.director_assessment){const a=s.director_assessment;target.append(el("summary",a.actor==="user"?"人工检查 · 已通过":a.status==="accepted_defective"?"Agent 检查 · 有缺陷采用":"Agent 检查 · 已采用"),el("p",a.verdict.summary,"quality-note"),el("p","已对照锁定身份与服装原图。此结论绑定当前文件和要求，不能保证所有未检查帧都一致。","muted"));for(const issue of a.verdict.issues||[])target.append(el("p",`${issue.expected}：${issue.evidence}`));target.open=wasOpen;return;}
  const summary=el("summary","画面质检 · "+(q?qualityLabels[q.status]:state.production_strategy!=="manual"?"等待 Agent 检查":enabled?"等待检查":"未开启"));target.append(summary);
  if(!q){const copy=el("p",enabled?"制作时会检查关键帧与分镜是否一致。":"在设置中填写视觉模型并开启画面质检。","muted");target.append(copy,button("前往设置",()=>changeView("settings")));target.open=wasOpen;return;}
  target.open=wasOpen||q.status==="needs_review";
  if(q.note)target.append(el("p",q.note,"quality-note"));
  target.append(el("p",q.identity_checked?"已提供人物参考，检查范围为关键帧。":"按分镜文字检查外观；跨镜头身份尚未验证。","muted"));
  const candidates=el("div",undefined,"quality-candidates");
  for(const c of q.candidates){
    const figure=el("figure"),chosen=q.selected_job===c.job_id&&["passed","accepted_manual"].includes(q.status);
    if(c.image){const preview=button("",()=>{qualityPreview={project:state.project_id,shot:s.shot_id,image:c.image,label:c.label};qualityKey="";previewKey="";renderQuality();updatePreview();},"quality-thumbnail");preview.setAttribute("aria-label","预览"+c.label);const img=el("img");img.src=c.image;img.alt=c.label;preview.append(img);figure.append(preview);}
    figure.append(el("figcaption",c.label+(chosen?" · 已采用":"")));
    if(c.verdict){figure.append(el("p",c.verdict.summary));for(const issue of c.verdict.issues){const p=el("p",undefined,"quality-evidence");p.append(el("strong",issue.severity==="major"?"需处理：":"提示："),el("span",issue.evidence),el("small","分镜要求："+issue.expected));figure.append(p);}}
    else figure.append(el("p",state.busy?"正在等待检查结果":"未取得有效检查结论","muted"));
    if(!chosen){const adopt=button("采用"+c.label,async()=>{if(dirty&&!await saveShot())return;const done=await perform("approve-quality",{shot_id:s.shot_id,run_id:q.run_id,job_id:c.job_id},"版本已采用，可以继续制作");if(done){qualityPreview=null;previewKey="";render();}});adopt.disabled=state.busy||!c.image;figure.append(adopt);}
    candidates.append(figure);
  }
  target.append(candidates);
  if(qualityPreview?.project===state.project_id&&qualityPreview?.shot===s.shot_id)target.append(button("返回采用的画面",()=>{qualityPreview=null;qualityKey="";previewKey="";renderQuality();updatePreview();}));
  if(q.status==="accepted_manual"){const resume=button("继续制作",()=>start("make",{},true),"primary");resume.disabled=state.busy;target.append(resume);}
  target.append(el("p","每个关键帧最多自动重做一次。视频运动、语音内容与口型不在本次检查范围内。","quality-scope"));
}
