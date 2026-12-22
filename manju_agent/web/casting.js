/* Casting extends the existing warm orange director desk inside the character page.
   Identity confirmation and generated-frame acceptance remain separate user actions. */
"use strict";
const castingDrafts = new Map();
let editorialKey = "";

function castingPrompt(c, kind) {
  return kind==="outfit"?`保持已确认定妆图中的同一个人物，只调整服装和状态。${c.appearance}。显示衣服细节，单个人物，无文字。`:`角色定妆肖像，${c.appearance}。单个人物，清晰五官和发型，简洁背景，无文字。`;
}
function followsIdentity(item, lock) {
  return refKey(item)===refKey(lock.reference)||(item.identity_origin?.asset_id===lock.reference.asset_id&&item.identity_origin?.version===lock.reference.version&&item.identity_origin?.sha256===lock.sha256);
}
function castingField(parent, label, value, multiline=false) {
  const field=el("label",undefined,"setting-field"), input=el(multiline?"textarea":"input");
  input.value=value||""; if(multiline){input.rows=4;input.maxLength=6000;}
  field.append(el("span",label),input); parent.append(field); return input;
}
function castingAction(label, action, data, primary=false) {
  const b=button(label,()=>perform(action,data,"角色设定已保存"),primary?"primary":"secondary");
  b.disabled=state.busy; return b;
}
function castingImport(c, kind, assetId, description) {
  const input=$("reference-file"); input.accept=".png,.jpg,.jpeg,.webp";
  input.onchange=async e=>{const file=e.target.files[0];if(!file)return;
    try{await uploadLibrary(file,{asset_id:assetId,name:c.name+(kind==="character"?" · 身份候选":" · 服装参考"),kind,description});const draft=castingDrafts.get(state.project_id+"/"+c.character_id);if(draft)draft.showAllFaces=true;sectionKey="";renderSection();toast("图片已入库，请选择具体版本并确认");}
    catch(ex){error(ex.message);}finally{e.target.value="";input.accept=".png,.jpg,.jpeg,.webp,.mp4,.wav,.mp3";}};
  input.click();
}
function buildCasting() {
  const body=$("section-body");
  $("section-title").textContent="角色定妆";
  $("section-description").textContent=state.production_strategy==="autonomous"?"Agent 按人物定妆并锁定，所有出场镜头自动引用；你也可以在这里调整基准。":"每个人物定妆一次，所有出场镜头自动引用；换装时再确认服装状态。";
  $("section-actions").append(button("参考素材库",()=>{libraryMode=true;sectionKey="";renderSection();}));
  const generate=button("生成整集关键帧",()=>start("keyframes",{},true),"primary");
  generate.disabled=state.busy||!state.casting_ready;$("section-actions").append(generate);
  if(!state.characters.some(c=>c.character_id===sectionCharacter))sectionCharacter=state.characters[0]?.character_id||"";
  const c=state.characters.find(c=>c.character_id===sectionCharacter);if(!c)return;
  const identity=state.visual_identities.find(i=>i.visual_identity_id===c.visual_identity_id);
  const draftKey=state.project_id+"/"+c.character_id;
  if(!castingDrafts.has(draftKey)){const kind=identity?.reference_lock&&c.outfits.some(o=>!o.reference_lock)?"outfit":"character";castingDrafts.set(draftKey,{kind,selected:kind==="character"&&identity?.reference_lock?refKey(identity.reference_lock.reference):"",prompts:{},showAllFaces:false,outfitId:c.outfits[0]?.outfit_id||"",seed:1});}
  const draft=castingDrafts.get(draftKey);
  const layout=el("div",undefined,"character-layout casting-layout"), roster=el("div",undefined,"character-roster");
  for(const character of state.characters){const i=state.visual_identities.find(i=>i.visual_identity_id===character.visual_identity_id);const row=button("",()=>{sectionCharacter=character.character_id;sectionKey="";renderSection();},"roster-row");selectedRow(row,character.character_id===sectionCharacter);row.append(icon("person"),el("strong",character.name),el("small",i?.reference_lock?"身份版本已锁定":"身份待定妆"));roster.append(row);}
  const content=el("div",undefined,"casting-content");
  if(state.casting_tasks?.length)renderCastingQueue(content);
  content.append(el("h2",c.name+" · 定妆确认"),el("p",c.appearance,"muted"));
  const lock=identity?.reference_lock, adopted=lock?libraryItem(refKey(lock.reference)):null;
  if(adopted){content.append(libraryPreview(adopted,"casting-portrait",`${c.name}已确认身份`),el("p",`${lock.actor==="agent"?"Agent 检查后锁定":"用户确认锁定"} ${adopted.asset_id} v${adopted.version} · ${lock.sha256.slice(0,12)}`,"casting-status"));}
  else content.append(el("p",state.production_strategy==="autonomous"?"身份待定妆。一键制作会生成少量候选，检查后锁定；已有用户基准会优先保留。":"身份尚未确认。上传或生成一张候选，比较后明确锁定。","casting-status"));
  const members=state.characters.filter(x=>x.visual_identity_id===c.visual_identity_id);
  if(lock&&members.length>1)content.append(el("p",`共用同一张已确认的脸：${members.map(x=>x.name).join("、")}。服装和湿透状态分别生成，身份保持引用此版本。`,"detail-note"));
  if(!lock){const bases=state.visual_identities.filter(i=>i.reference_lock&&i.visual_identity_id!==c.visual_identity_id);if(bases.length){content.append(el("h3","是已有人物的另一种状态？"));const base=choice(bases.map(i=>[i.visual_identity_id,i.name+" · 已确认版本"]),"选择共用脸的已定妆人物");content.append(base,castingAction("确认共用此人物的脸","share-identity",{},true));const shareButton=content.lastElementChild;shareButton.onclick=()=>perform("share-identity",{character_id:c.character_id,visual_identity_id:base.value,confirm_shared:true},"已共用确认身份，不需要另外生成一张脸");}}
  content.append(el("h3","候选与素材版本"));
  const kind=choice([["character","身份候选 / 补充视图"],["outfit","服装与状态参考"]],"查看候选用途");kind.value=draft.kind;kind.onchange=()=>{draft.kind=kind.value;draft.selected="";sectionKey="";renderSection();};content.append(kind);
  const allAssets=(state.library||[]).filter(i=>i.kind===draft.kind&&i.media_type==="image");
  const assets=lock&&draft.kind==="character"&&!draft.showAllFaces?allAssets.filter(i=>followsIdentity(i,lock)):allAssets, grid=el("div",undefined,"casting-candidates");
  if(lock&&draft.kind==="character"){if(!draft.showAllFaces&&draft.selected&&!assets.some(i=>refKey(i)===draft.selected))draft.selected=refKey(lock.reference);const others=button(draft.showAllFaces?"只看当前身份与参考派生候选":"查看其他身份候选（选用会更换共享脸）",()=>{draft.showAllFaces=!draft.showAllFaces;sectionKey="";renderSection();});content.append(others);}
  for(const item of assets){const f=el("figure"),select=button("",()=>{draft.selected=refKey(item);sectionKey="";renderSection();},"casting-thumbnail");select.setAttribute("aria-label",`选择 ${item.name||item.asset_id} v${item.version}`);selectedRow(select,draft.selected===refKey(item));select.append(libraryPreview(item,"",item.name||item.asset_id));f.append(select,el("figcaption",`${item.name||item.asset_id} · v${item.version}`),el("small",item.asset_id));grid.append(f);}
  if(!assets.length)grid.append(el("p","还没有这一用途的图片。可直接上传，或在右侧生成单张候选。","muted"));content.append(grid);
  if(state.casting_errors?.length){const issues=el("details");issues.open=!state.casting_ready;issues.append(el("summary","制作前检查 · "+state.casting_errors.length+" 项待处理"));for(const message of state.casting_errors)issues.append(el("p",message,"detail-note"));content.append(issues);}
  else content.append(el("p",state.production_strategy==="autonomous"?"角色参考已就绪。Agent 继续逐镜检查，并在交付前检查整集；参考参与生成不保证完全不漂移。":"角色参考已就绪。生成参考能够提高控制能力，仍须集中验收整集画面。","detail-note"));
  const appearances=el("div",undefined,"appearance-links");content.append(el("h3","自动引用本人物的出场镜头"));for(const s of characterShots(c))appearances.append(button(`镜头 ${s.index}`,async()=>{await selectShot(s.index-1);await changeView("storyboard");}));content.append(appearances);layout.append(roster,content);body.append(layout);
  const detail=detailHeading("身份与服装版本",`剧情角色 ${c.character_id}`);
  facts(detail,[["视觉身份",c.visual_identity_id],["共享角色",state.characters.filter(x=>x.visual_identity_id===c.visual_identity_id).map(x=>x.name).join("、")],["身份版本",lock?`${lock.reference.asset_id} v${lock.reference.version}`:"尚未确认"]]);
  const sharing=el("details",undefined,"casting-generator");sharing.append(el("summary","共享 / 拆分视觉身份"));
  const shared=choice(state.visual_identities.map(i=>[i.visual_identity_id,i.name+" · "+i.visual_identity_id]),"共享视觉身份");shared.value=c.visual_identity_id;sharing.append(shared);
  const share=button("确认与所选身份共用一张脸",()=>perform("share-identity",{character_id:c.character_id,visual_identity_id:shared.value,confirm_shared:true},"共享身份关系已明确确认"));share.disabled=state.busy;sharing.append(share);
  const split=castingField(sharing,"创建独立视觉身份 ID","");const splitButton=button("绑定新的独立身份",()=>perform("new-identity",{character_id:c.character_id,visual_identity_id:split.value.trim()}));splitButton.disabled=state.busy;sharing.append(splitButton);detail.append(sharing);
  detail.append(el("h3","确认所选图片"));
  const selected=libraryItem(draft.selected);
  if(selected){detail.append(el("p",`${selected.asset_id} v${selected.version}`));if(selected.kind==="character"){const current=lock&&refKey(lock.reference)===refKey(selected);const confirm=castingAction(current?"此身份版本已确认 · 全部镜头共用":"确认此人物身份 · 全部镜头共用","confirm-identity",{character_id:c.character_id,reference:asRef(selected,c.character_id)},true);confirm.disabled=state.busy||!!current;detail.append(confirm);}detail.append(libraryPreview(selected,"quality-reference",selected.name));if(selected.kind==="character")detail.append(castingAction("补充半身 / 全身参考（可选）","supplement-identity",{character_id:c.character_id,reference:asRef(selected,c.character_id)}));}
  else detail.append(el("p","在中央选择一张具体版本。选择只用于预览，点击确认后才会锁定。","muted"));
  if(identity?.supplemental?.length){detail.append(el("p","补充参考："+identity.supplemental.map(l=>`${l.reference.asset_id} v${l.reference.version}`).join("、")),castingAction("移除可选补充视图","clear-supplement",{character_id:c.character_id}));}
  detail.append(el("p","每个关键帧最多输入 3 张参考。通过身份和服装审核的单人定妆图可同时用于脸和服装。审核时仍分别对照原始身份图和服装图。","detail-note"));
  for(const outfit of c.outfits){detail.append(el("h3",outfit.outfit_id),el("p",outfit.description));const stateInput=castingField(detail,"服装状态（如 干燥 / 湿透）",outfit.state);const ol=outfit.reference_lock;detail.append(el("p",ol?`已锁定 ${ol.reference.asset_id} v${ol.reference.version}`:"服装版本待确认","casting-status"));if(ol){const oi=libraryItem(refKey(ol.reference));if(oi)detail.append(libraryPreview(oi,"quality-reference",outfit.description));}
    if(selected?.kind==="outfit"){const b=button("确认所选服装版本与状态",()=>perform("confirm-outfit",{character_id:c.character_id,outfit_id:outfit.outfit_id,state:stateInput.value,reference:asRef(selected,outfit.outfit_id)}));b.disabled=state.busy;detail.append(b);}}
  const newOutfit=el("details",undefined,"casting-generator");newOutfit.append(el("summary","新增服装 / 状态版本"));const outfitId=castingField(newOutfit,"服装 ID","");const outfitDescription=castingField(newOutfit,"服装说明","");const outfitState=castingField(newOutfit,"服装状态","");const addOutfit=button("添加待确认服装",()=>perform("add-outfit",{character_id:c.character_id,outfit_id:outfitId.value.trim(),description:outfitDescription.value.trim(),state:outfitState.value.trim()},"服装已添加，请选择图片确认版本"));addOutfit.disabled=state.busy;newOutfit.append(addOutfit);detail.append(newOutfit);
  detail.append(el("h3","上传定妆图片"));const assetId=castingField(detail,"素材 ID（重复导入增加版本）",`look_${c.character_id.slice(0,35)}_${draft.kind}`);const upload=button("选择图片并入库",()=>castingImport(c,draft.kind,assetId.value.trim(),c.appearance));upload.disabled=state.busy;detail.append(upload);
  const generator=el("details",undefined,"casting-generator");generator.append(el("summary",lock?"基于已确认人物生成服装 / 状态候选":"生成一张身份候选"),el("p",lock?`自动用 Qwen 引用 ${lock.reference.asset_id} v${lock.reference.version}，只改变所需服装/状态。结果仍需比较确认。`:"先用 Z-Image 生成初始人物，再确认一张脸。服装变化将在这张脸上编辑。","detail-note"));
  draft.prompts||={};const prompt=castingField(generator,"定妆提示词",draft.prompts[draft.kind]||castingPrompt(c,draft.kind),true);prompt.oninput=()=>draft.prompts[draft.kind]=prompt.value;
  const seed=castingField(generator,"随机种子（修改后生成新候选）",String(draft.seed));seed.type="number";seed.min="0";seed.max="9007199254740991";seed.oninput=()=>draft.seed=Number(seed.value);
  const route=choice(lock?[["reference","Qwen · 自动引用已确认身份"]]:[["text","Z-Image · 创建初始身份"]],"候选生成路线");generator.append(route);
  let outfitChoice;if(draft.kind==="outfit"){const label=el("label",undefined,"setting-field");outfitChoice=choice(c.outfits.map(o=>[o.outfit_id,o.outfit_id+" · "+(o.state||o.description)]),"选择要生成的服装状态");outfitChoice.value=draft.outfitId;outfitChoice.onchange=()=>draft.outfitId=outfitChoice.value;label.append(el("span","生成哪个服装状态"),outfitChoice);generator.append(label);}
  const retryFailed=el("input"),retryLabel=el("label",undefined,"check");
  retryFailed.type="checkbox";retryLabel.append(retryFailed,el("span","修复错误后重试失败任务"));generator.append(retryLabel);
  const create=button(lock?"生成同人物变化候选":"生成初始人物候选",()=>{perform("generate-look",{character_id:c.character_id,kind:draft.kind,outfit_id:outfitChoice?.value||"",prompt:prompt.value,seed:Number(seed.value),reference:lock?.reference||null,retry_failed:retryFailed.checked});});create.disabled=state.busy||(draft.kind==="outfit"&&(!lock||!c.outfits.length));generator.append(create);if(draft.kind==="outfit"&&!lock)generator.append(el("p","先确认人物身份，再生成服装状态，避免另外造出一张脸。","detail-note"));detail.append(generator);
  for(const input of detail.querySelectorAll("input,textarea,select"))input.disabled=state.busy;
}

function renderEditorial() {
  const s=shot(), q=s?.editorial, target=$("editorial-review");target.hidden=!state.character_lock_enabled;
  const key=JSON.stringify([s?.shot_id,q,s?.director_assessment,s?.stale,state.busy]);if(key===editorialKey)return;editorialKey=key;
  target.replaceChildren(el("summary","镜头画面验收"));
  if(s?.director_assessment){target.append(el("p",s.director_assessment.status==="accepted_defective"?"Agent 按项目策略采用有缺陷结果，未标成一致性通过。":"Agent 已检查并采用当前版本，无需再次人工确认。","detail-note"));return;}
  if(!q){target.append(el("p","先在角色页完成一次人物定妆，再生成镜头画面。这里验收生成结果；可在画面页一次采用整集。","detail-note"));return;}
  target.open=true;target.append(el("p",q.status==="accepted_manual"?"已人工采用 · "+(q.automatic_check==="not_checked"?"未自动检查":"自动检查状态："+qualityLabels[q.automatic_check]):q.note,"detail-note"));
  const grid=el("div",undefined,"quality-candidates");for(const c of q.candidates){const f=el("figure");if(c.image){const im=el("img");im.src=c.image;im.alt=c.label;im.className="quality-reference";f.append(im);}f.append(el("figcaption",c.label+(q.status==="accepted_manual"&&q.selected_job===c.job_id?" · 已采用":"")));const choose=button("明确采用此版本",()=>perform("approve-keyframe",{shot_id:s.shot_id,review_id:q.review_id,job_id:c.job_id},"关键帧版本已采用"));choose.disabled=state.busy||!c.image;f.append(choose);grid.append(f);}target.append(grid);
  if(s.reference_input_map?.length){const inputs=el("details");inputs.append(el("summary","查看实际参考输入顺序"));for(const r of s.reference_input_map)inputs.append(el("p",`${r.label} → ${r.input} · ${r.identity_targets?.length?"单人定妆（身份和服装）":refKinds[r.purpose]} · ${r.asset_id} v${r.version} · ${r.targets.join("、")}`));target.append(inputs);}
}

function fillShotCast(s) {
  const box=$("shot-cast-bindings");box.replaceChildren();if(!state.character_lock_enabled)return;
  box.append(el("h3","引用已定妆人物"));
  for(const c of state.characters){const cast=(s?.characters||[]).find(r=>r.character_id===c.character_id),row=el("div"),label=el("label",undefined,"check"),present=el("input");present.type="checkbox";present.dataset.cast=c.character_id;present.checked=!!cast;present.disabled=state.busy;label.append(present,el("span",c.name));row.append(label);
    const select=choice([["",c.outfits.length?"未选择服装":"无独立服装版本"],...c.outfits.map(o=>[o.outfit_id,o.outfit_id+" · "+(o.state||o.description)])],c.name+"的服装");select.value=cast?.outfit_id||"";select.dataset.character=c.character_id;select.disabled=state.busy||!present.checked;select.onchange=setDirty;present.onchange=()=>{select.disabled=state.busy||!present.checked;setDirty();};row.append(select);box.append(row);}
  box.append(el("p","人物身份和服装已从角色页自动引用。只有出场人物或服装状态有变化时才需在此修改，无需逐镜定妆。","detail-note"));
}
function shotCastFields() {
  if(!state.character_lock_enabled)return {};
  const box=$("shot-cast-bindings");
  return {characters:[...box.querySelectorAll("input[data-cast]:checked")].map(input=>({...(shot()?.characters||[]).find(c=>c.character_id===input.dataset.cast),character_id:input.dataset.cast,outfit_id:[...box.querySelectorAll("select")].find(s=>s.dataset.character===input.dataset.cast)?.value||null}))};
}

function renderCastingQueue(content){
  const rows=state.casting_tasks,checks=[],project_id=state.project_id;
  const section=el("section",undefined,"casting-batch");
  const blocked=Boolean(state.casting_blocker);
  section.append(el("h2","本批定妆候选"),el("p","逐项核对人物与设定。尚未通过检查的候选只能查看，可在下方补充身份或服装基准。","muted"));
  if(blocked)section.append(el("p",state.casting_blocker,"notice"));
  const save=button("保存本批确认",async()=>{
    if(save.disabled)return;
    save.disabled=true;
    const confirmations=checks.map(({id,box,shared})=>({confirmation_id:id,confirm:box.checked,confirm_shared:shared?.checked||false}));
    if(!await perform("confirm-casting-batch",{project_id,confirmations},"定妆已保存，可继续下一步制作"))validate();
  },"primary");
  const validate=()=>{save.disabled=state.busy||blocked||!checks.length||checks.some(({box,shared})=>!box.checked||(shared&&!shared.checked));};
  function checkbox(parent,text){
    const label=el("label",undefined,"check recovery-confirm"),box=el("input");
    box.type="checkbox";box.disabled=state.busy||blocked;box.onchange=validate;
    label.append(box,el("span",text));parent.append(label);return box;
  }
  for(const task of rows){
    const article=el("article",undefined,"casting-audition"),detail=el("div");
    if(task.media){
      const image=el("img");image.src=task.media;image.alt=task.name+"定妆候选";
      const preview=button("",()=>{const body=recoveryPanel("portrait",image.alt),full=el("img");full.src=task.media;full.alt=image.alt;full.className="recovery-portrait";body.append(full,el("p",task.description));});
      preview.className="audition-preview";preview.append(image);article.append(preview);
    }
    detail.append(el("strong",task.name+" · "+(task.outfit_id?"服装 "+task.outfit_id:"身份")),
      el("p",task.description),el("p",task.message,task.can_confirm?"muted":"notice"));
    for(const issue of task.issues||[]){
      detail.append(el("p",[issue.expected,issue.evidence].filter(Boolean).join(" · "),"muted"));
    }
    if(task.can_confirm){
      const box=checkbox(detail,"我确认采用此版本");
      const shared=task.shared?checkbox(detail,"我确认以下角色共用同一张脸 "+task.members.map(m=>m.name+" ("+m.id+")").join("、")):null;
      checks.push({id:task.confirmation_id,box,shared});
    }else{
      detail.append(button("定位角色并补充参考",()=>{
        sectionCharacter=task.character_id;sectionKey="";renderSection();
        document.querySelector(".casting-content > h2")?.scrollIntoView({block:"start"});
      }));
    }
    article.append(detail);section.append(article);
  }
  validate();
  if(checks.length)section.append(save);
  content.append(section);
}
