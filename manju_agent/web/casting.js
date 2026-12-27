/* Casting extends the existing warm orange director desk inside the character page.
   Identity confirmation and generated-frame acceptance remain separate user actions. */
"use strict";
const castingDrafts = new Map();
let checkedBatch={key:"",selections:new Map()};
let editorialKey = "";

function castingPrompt(c, kind) {
  const clothing=c.outfits.length===1?"穿着"+c.outfits[0].description+"，"+c.outfits[0].state+"。":"";
  return (kind==="outfit"?"保持已确认的脸，只调整指定服装和状态。":c.appearance+"。"+clothing)+
    "单人正面半身定妆，五官清晰，均匀柔光，浅灰纯色背景，无道具、文字或拼图。";
}
function castingScope(c,kind,outfitId=""){
  return {project_id:state.project_id,casting_scope:state.casting_scope,character_id:c.character_id,
    kind,outfit_id:kind==="outfit"?outfitId:""};
}
function castingRoute(lock){
  const cloud=state.project?.production_mode==="cloud";
  const model=cloud?(state.project.image_model||"项目图片模型"):(lock?"Qwen":"Z-Image");
  return {
    option:lock?["reference",model+" · 自动引用已确认身份"]:["text",model+" · 创建初始身份"],
    note:lock?`使用 ${model} 引用已确认身份 v${lock.reference.version}。生成后请核对人物与服装。`:
      `先用 ${model} 生成初始人物，再确认一张脸。服装变化将在这张脸上编辑。`
  };
}
function roleCandidates(c,kind,outfitId,lock){
  return (state.library||[]).filter(item=>{
    const source=item.casting_origin;
    if(!source||!item.source_job||!item.url||item.kind!==kind||item.media_type!=="image"||
       source.project_id!==state.project_id||source.character_id!==c.character_id||
       source.visual_identity_id!==c.visual_identity_id)return false;
    if(kind==="character")return true;
    const face=item.identity_origin;
    return source.outfit_id===outfitId&&lock&&face&&face.asset_id===lock.reference.asset_id&&
      face.version===lock.reference.version&&face.sha256===lock.sha256;
  }).sort((a,b)=>b.created-a.created);
}
function renderPortraitChoices(content,c,draft,lock,checkRequired){
  const scope=castingScope(c,draft.kind,draft.outfitId);
  const task=(state.casting_tasks||[]).find(t=>t.character_id===c.character_id&&t.outfit_id===scope.outfit_id);
  const group=state.visual_identities.find(i=>i.visual_identity_id===c.visual_identity_id);
  const members=state.characters.filter(x=>x.visual_identity_id===c.visual_identity_id);
  const combined=draft.kind==="character"&&members.length===1&&c.outfits.length===1&&!c.outfits[0].reference_lock;
  const target=draft.kind==="outfit"?c.outfits.find(o=>o.outfit_id===draft.outfitId):null;
  if(task&&!task.can_confirm)content.append(el("p","自动定妆未通过。选用后将记录为人工确认，并保留原审核意见。","notice"));
  if(members.length>1)content.append(el("p","共享身份的角色有 "+members.map(m=>m.name).join("、")+"，更换身份会同时影响这些角色。","notice"));
  if(target)content.append(el("p",target.description+" · "+target.state,"detail-note"));
  const include=el("input");include.type="checkbox";include.checked=false;
  if(combined){
    const label=el("label",undefined,"check");
    label.append(include,el("span","同时确认图中服装符合「"+c.outfits[0].description+" · "+c.outfits[0].state+"」"));
    content.append(label,el("p","只确认身份时，继续制作会单独处理服装。","muted"));
  }
  const actions=el("div",undefined,"portrait-actions");
  const generate=button("重新生成一张",async()=>{
    if(generate.disabled)return;
    generate.disabled=true;
    if(!await perform("generate-look",{...scope,regenerate:true},"已请求生成一张定妆候选"))generate.disabled=false;
  });
  const upload=button("上传参考并选用",()=>uploadPortrait({...scope,include_outfit:include.checked}));
  generate.disabled=state.busy||checkRequired||(draft.kind==="outfit"&&(!lock||!target));
  upload.disabled=state.busy||(draft.kind==="outfit"&&!target);
  actions.append(generate,upload);content.append(actions);
  const grid=el("div",undefined,"casting-candidates portrait-options");
  const assets=roleCandidates(c,draft.kind,draft.outfitId,lock);
  const options=task?.alternatives||[];
  function card(src,label,detail,action,body,current,item){
    const f=el("figure"),img=el("img");img.src=src;img.alt=c.name+" · "+label;
    const preview=button("",()=>{
      const panel=recoveryPanel("portrait",img.alt),full=el("img");full.src=src;full.alt=img.alt;full.className="recovery-portrait";
      panel.append(full,el("p",detail||label));
    },"casting-thumbnail");
    preview.setAttribute("aria-label","放大查看"+label);preview.append(img);
    const select=button(current?"已选用":"选用这张",async()=>{
      if(select.disabled)return;
      select.disabled=true;
      if(!await perform(action,{...scope,...body,include_outfit:include.checked},"已保存 "+c.name+" 的定妆选择"))select.disabled=false;
    },"primary");
    select.disabled=state.busy||current;
    f.append(preview,el("figcaption",label),select);
    if(detail){const info=el("details");info.append(el("summary","查看审核意见"),el("p",detail));f.append(info);}
    if(item)f.append(button("查看版本与更多操作",()=>{draft.selected=refKey(item);sectionKey="";renderSection();}));
    grid.append(f);
  }
  for(const opt of options){
    if(!opt.media)continue;
    const detail=[opt.summary,...(opt.issues||[]).map(x=>x.evidence)].filter(Boolean).join(" · ");
    card(opt.media,opt.redraw?"自动返工 "+opt.redraw:"首次候选",detail,"adopt-portrait",{token:opt.token},false);
  }
  for(const item of assets){
    if(task?.job_id===item.source_job||options.some(opt=>opt.job_id===item.source_job))continue;
    const current=(target||group)?.reference_lock?.reference;
    card(item.url,(item.name||c.name)+" · v"+item.version,"",target?"confirm-outfit":"confirm-identity",
      {reference:asRef(item,target?.outfit_id||c.character_id)},current&&refKey(current)===refKey(item),item);
  }
  if(!grid.children.length)content.append(el("p","当前角色还没有可选的生成图。可以生成一张、上传参考，或主动从参考素材库选用。","muted"));
  content.append(grid);
  return assets.find(i=>refKey(i)===draft.selected);
}
function castingField(parent, label, value, multiline=false) {
  const field=el("label",undefined,"setting-field"), input=el(multiline?"textarea":"input");
  input.value=value||""; if(multiline){input.rows=4;input.maxLength=6000;}
  field.append(el("span",label),input); parent.append(field); return input;
}
function renderOutfit(detail,c,outfit,selected){
  const lock=outfit.reference_lock;
  detail.append(el("h3",outfit.description));
  if(selected){
    const scope=castingScope(c,"outfit",outfit.outfit_id);
    const field=castingField(detail,"服装状态（如 干燥 / 湿透）",outfit.state);
    field.maxLength=1000;
    const confirm=button("确认所选服装版本与状态",()=>perform("confirm-outfit",{
      ...scope,state:field.value,reference:asRef(selected,outfit.outfit_id)
    },"服装版本与状态已确认"));
    confirm.disabled=state.busy;
    detail.append(confirm);
  }else{
    detail.append(el("p","服装状态 · "+(outfit.state||"未指定"),"outfit-state"));
  }
  detail.append(el("p",lock?`已锁定 v${lock.reference.version}`:"服装版本待确认","casting-status"));
  if(lock){
    const item=libraryItem(refKey(lock.reference));
    if(item)detail.append(libraryPreview(item,"quality-reference",outfit.description));
  }
}
function castingAction(label, action, data, primary=false) {
  const b=button(label,()=>perform(action,data,"角色设定已保存"),primary?"primary":"secondary");
  b.disabled=state.busy; return b;
}
function uploadPortrait(scope){
  const input=$("reference-file");input.accept=".png,.jpg,.jpeg,.webp";
  input.onchange=async e=>{
    const file=e.target.files[0];
    try{
      if(!file)return;
      if(file.size>128*1024*1024)throw Error("素材不能超过128MB");
      const content=await new Promise((resolve,reject)=>{
        const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(",")[1]);
        reader.onerror=reject;reader.readAsDataURL(file);
      });
      await perform("upload-portrait",{...scope,filename:file.name,content},"参考已上传并确认");
    }catch(ex){error(ex.message);}
    finally{input.value="";input.accept=".png,.jpg,.jpeg,.webp,.mp4,.wav,.mp3";}
  };
  input.click();
}
function buildCasting(checkRequired=false) {
  const body=$("section-body");
  $("section-actions").append(button("参考素材库",async()=>{
    librarySelected="";libraryMode=true;sectionKey="";
    try{await refresh();}catch(ex){libraryMode=false;error(ex.message);}
  }));
  const generate=button("生成整集关键帧",()=>start("keyframes",{},true),"primary");
  generate.disabled=state.busy||checkRequired||!state.casting_ready;$("section-actions").append(generate);
  if(!state.characters.some(c=>c.character_id===sectionCharacter))sectionCharacter=state.casting_tasks?.[0]?.character_id||state.characters[0]?.character_id||"";
  const c=state.characters.find(c=>c.character_id===sectionCharacter);if(!c)return;
  const identity=state.visual_identities.find(i=>i.visual_identity_id===c.visual_identity_id);
  const draftKey=state.project_id+"/"+c.character_id;
  const pending=state.casting_tasks?.find(t=>t.character_id===c.character_id&&!t.can_confirm);
  const draft=castingDrafts.get(draftKey)||{selected:"",prompts:{},seed:1};
  if(draft.scope!==state.casting_scope||!draft.kind){
    draft.scope=state.casting_scope;draft.selected="";
    draft.kind=pending?(pending.outfit_id?"outfit":"character"):identity?.reference_lock&&c.outfits.some(o=>!o.reference_lock)?"outfit":"character";
    draft.outfitId=pending?.outfit_id||c.outfits.find(o=>!o.reference_lock)?.outfit_id||c.outfits[0]?.outfit_id||"";
    castingDrafts.set(draftKey,draft);
  }
  const layout=el("div",undefined,"character-layout casting-layout"), roster=el("div",undefined,"character-roster");
  for(const character of state.characters){
    const i=state.visual_identities.find(i=>i.visual_identity_id===character.visual_identity_id);
    const task=state.casting_tasks?.find(t=>t.character_id===character.character_id);
    const row=button("",()=>{sectionCharacter=character.character_id;sectionKey="";renderSection();},"roster-row");
    selectedRow(row,character.character_id===sectionCharacter);
    row.append(icon("person"),el("strong",character.name),el("small",task?(task.outfit_id?"服装待处理":"身份待处理"):i?.reference_lock?"身份版本已锁定":"身份待定妆"));
    roster.append(row);
  }
  const content=el("div",undefined,"casting-content");
  if(state.casting_tasks?.length&&state.production_strategy!=="autonomous")renderCastingQueue(content,c.character_id);
  content.append(el("h2",c.name+" · 定妆确认"),el("p",c.appearance,"muted"));
  const lock=identity?.reference_lock, adopted=lock?libraryItem(refKey(lock.reference)):null;
  if(adopted){content.append(libraryPreview(adopted,"casting-portrait",`${c.name}已确认身份`),el("p",`${lock.actor==="agent"?"自动导演检查后锁定":"用户确认锁定"} · 身份 v${adopted.version}`,"casting-status"));}
  else content.append(el("p",state.production_strategy==="autonomous"?"身份待定妆。一键制作会生成少量候选，检查后锁定；已有用户基准会优先保留。":"身份尚未确认。上传或生成一张候选，比较后明确锁定。","casting-status"));
  const members=state.characters.filter(x=>x.visual_identity_id===c.visual_identity_id);
  if(lock&&members.length>1)content.append(el("p",`共用同一张已确认的脸：${members.map(x=>x.name).join("、")}。服装和湿透状态分别生成，身份保持引用此版本。`,"detail-note"));
  content.append(el("h3","本项目 · "+c.name+"的候选"));
  const kind=choice([["character","身份候选"],...(c.outfits.length?[["outfit","服装与状态候选"]]:[])],"查看候选用途");
  kind.value=draft.kind;kind.onchange=()=>{draft.kind=kind.value;draft.selected="";sectionKey="";renderSection();};content.append(kind);
  if(draft.kind==="outfit"){
    const pick=choice(c.outfits.map(o=>[o.outfit_id,o.description+" · "+o.state]),"服装与状态");
    pick.value=draft.outfitId;pick.onchange=()=>{draft.outfitId=pick.value;draft.selected="";sectionKey="";renderSection();};content.append(pick);
  }
  const selected=renderPortraitChoices(content,c,draft,lock,checkRequired);
  if(state.casting_errors?.length){const issues=el("details");issues.open=!state.casting_ready;issues.append(el("summary","制作前检查 · "+state.casting_errors.length+" 项待处理"));for(const message of state.casting_errors)issues.append(el("p",message,"detail-note"));content.append(issues);}
  else content.append(el("p",state.production_strategy==="autonomous"?"角色参考已就绪。自动导演会逐镜检查，并在交付前检查整集。使用参考后画面仍可能发生偏差。":"角色参考已就绪。生成参考能够提高控制能力，仍须集中验收整集画面。","detail-note"));
  const appearances=el("div",undefined,"appearance-links");content.append(el("h3","自动引用本人物的出场镜头"));for(const s of characterShots(c))appearances.append(button(`镜头 ${s.index}`,async()=>{await selectShot(s.index-1);await changeView("storyboard");}));content.append(appearances);layout.append(roster,content);body.append(layout);
  const detail=detailHeading("身份与服装版本",c.name);
  if(state.project?.audio_mode==="native_locked")renderNativeSample(detail,c);
  facts(detail,[["共享角色",members.map(x=>x.name).join("、")],["身份版本",lock?`v${lock.reference.version}`:"尚未确认"]]);
  const versions=el("details",undefined,"casting-versions");
  versions.append(el("summary","查看版本标识"),el("p",`角色 ${c.character_id} · 视觉身份 ${c.visual_identity_id}`,"detail-note"));
  const record=(label,ref)=>versions.append(el("p",label+(ref?` · ${ref.asset_id} v${ref.version}`:""),"detail-note"));
  if(lock){
    record("身份",lock.reference);
    if(lock.sha256)versions.append(el("p","SHA-256 · "+lock.sha256,"detail-note"));
  }
  for(const item of identity?.supplemental||[])record("补充参考",item.reference);
  for(const outfit of c.outfits)record(outfit.description+" · "+outfit.outfit_id,outfit.reference_lock?.reference);
  if(selected)record("所选候选",selected);
  detail.append(versions);
  const allowed=state.visual_identities.filter(i=>i.visual_identity_id!==c.visual_identity_id&&
    !c.forbidden_identities?.includes(i.visual_identity_id)&&state.characters.some(x=>x.visual_identity_id===i.visual_identity_id));
  const sharing=el("details",undefined,"casting-generator");
  sharing.append(el("summary",allowed.length?"共享 / 拆分视觉身份":"创建独立视觉身份"));
  if(allowed.length){
    const shared=choice(allowed.map(i=>[i.visual_identity_id,i.name+" · "+i.visual_identity_id]),"共享视觉身份");
    const share=button("确认与所选身份共用一张脸",()=>perform("share-identity",{...castingScope(c,"character"),visual_identity_id:shared.value,confirm_shared:true},"共享身份关系已确认"));
    share.disabled=state.busy;sharing.append(shared,share);
  }
  const split=castingField(sharing,"创建独立视觉身份 ID","");const splitButton=button("绑定新的独立身份",()=>perform("new-identity",{...castingScope(c,"character"),visual_identity_id:split.value.trim()}));splitButton.disabled=state.busy;sharing.append(splitButton);
  detail.append(sharing);
  detail.append(el("h3","确认所选图片"));
  if(selected){
    const reference={...castingScope(c,"character"),reference:asRef(selected,c.character_id)};
    detail.append(el("p",`${selected.kind==="character"?"身份":"服装"}候选 v${selected.version}`));
    if(selected.kind==="character"){
      const current=lock&&refKey(lock.reference)===refKey(selected);
      const confirm=castingAction(current?"此身份版本已确认 · 全部镜头共用":"确认此人物身份 · 全部镜头共用","confirm-identity",reference,true);
      confirm.disabled=state.busy||!!current;detail.append(confirm);
    }
    detail.append(libraryPreview(selected,"quality-reference",selected.name));
    if(selected.kind==="character")detail.append(castingAction("补充半身 / 全身参考（可选）","supplement-identity",reference));
  }
  else detail.append(el("p","在候选图下直接选用，或点开版本查看更多操作。","muted"));
  if(identity?.supplemental?.length){detail.append(el("p",`补充参考 · ${identity.supplemental.length} 张`),castingAction("移除可选补充视图","clear-supplement",{character_id:c.character_id}));}
  detail.append(el("p","每个关键帧最多输入 3 张参考。通过身份和服装审核的单人定妆图可同时用于脸和服装。审核时仍分别对照原始身份图和服装图。","detail-note"));
  if(c.outfits.length&&selected?.kind!=="outfit")detail.append(el("p","如需修改服装状态，请在对应的服装候选下点击「查看版本与更多操作」。","detail-note"));
  for(const outfit of c.outfits){
    const candidate=selected?.kind==="outfit"&&draft.outfitId===outfit.outfit_id?selected:null;
    renderOutfit(detail,c,outfit,candidate);
  }
  const newOutfit=el("details",undefined,"casting-generator");newOutfit.append(el("summary","新增服装 / 状态版本"));const outfitId=castingField(newOutfit,"服装 ID","");const outfitDescription=castingField(newOutfit,"服装说明","");const outfitState=castingField(newOutfit,"服装状态","");const addOutfit=button("添加待确认服装",()=>perform("add-outfit",{character_id:c.character_id,outfit_id:outfitId.value.trim(),description:outfitDescription.value.trim(),state:outfitState.value.trim()},"服装已添加，请选择图片确认版本"));addOutfit.disabled=state.busy;newOutfit.append(addOutfit);detail.append(newOutfit);
  const route=castingRoute(lock);
  const generator=el("details",undefined,"casting-generator");generator.append(el("summary",lock?"基于已确认人物生成服装 / 状态候选":"生成一张身份候选"),el("p",route.note,"detail-note"));
  draft.prompts||={};const prompt=castingField(generator,"定妆提示词",draft.prompts[draft.kind]||castingPrompt(c,draft.kind),true);prompt.oninput=()=>draft.prompts[draft.kind]=prompt.value;
  const seed=castingField(generator,"随机种子（修改后生成新候选）",String(draft.seed));seed.type="number";seed.min="0";seed.max="9007199254740991";seed.oninput=()=>draft.seed=Number(seed.value);
  generator.append(choice([route.option],"候选生成路线"));
  let outfitChoice;if(draft.kind==="outfit"){const label=el("label",undefined,"setting-field");outfitChoice=choice(c.outfits.map(o=>[o.outfit_id,o.outfit_id+" · "+(o.state||o.description)]),"选择要生成的服装状态");outfitChoice.value=draft.outfitId;outfitChoice.onchange=()=>draft.outfitId=outfitChoice.value;label.append(el("span","生成哪个服装状态"),outfitChoice);generator.append(label);}
  const retryFailed=el("input"),retryLabel=el("label",undefined,"check");
  retryFailed.type="checkbox";retryLabel.append(retryFailed,el("span","修复错误后重试失败任务"));generator.append(retryLabel);
  const create=button(lock?"生成同人物变化候选":"生成初始人物候选",()=>{perform("generate-look",{...castingScope(c,draft.kind,outfitChoice?.value),prompt:prompt.value,seed:Number(seed.value),reference:lock?.reference||null,retry_failed:retryFailed.checked});});create.disabled=state.busy||checkRequired||(draft.kind==="outfit"&&(!lock||!c.outfits.length));generator.append(create);if(draft.kind==="outfit"&&!lock)generator.append(el("p","先确认人物身份，再生成服装状态，避免另外造出一张脸。","detail-note"));detail.append(generator);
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

function renderCastingQueue(content,role){
  const rows=state.casting_tasks,checks=[],project_id=state.project_id;
  const key=JSON.stringify([project_id,state.casting_scope,rows.map(t=>t.confirmation_id),state.casting_blocker]);
  if(key!==checkedBatch.key)checkedBatch={key,selections:new Map()};
  const accepted=checkedBatch.selections;
  const section=el("section",undefined,"casting-batch");
  const blocked=Boolean(state.casting_blocker);
  section.append(el("h2","本批定妆候选"),el("p","逐项核对本批已通过检查的人物与设定。","muted"));
  if(blocked)section.append(el("p",state.casting_blocker,"notice"));
  const save=button("保存本批确认",async()=>{
    if(save.disabled)return;
    save.disabled=true;
    const confirmations=checks.map(({id,box,shared})=>({confirmation_id:id,confirm:box.checked,confirm_shared:shared?.checked||false}));
    if(!await perform("confirm-casting-batch",{project_id,confirmations},"定妆已保存，可继续下一步制作"))validate();
  },"primary");
  const validate=()=>{
    for(const {id,box,shared} of checks)accepted.set(id,[box.checked,shared?.checked||false]);
    save.disabled=state.busy||blocked||!checks.length||checks.some(({box,shared})=>!box.checked||(shared&&!shared.checked));
    if(role&&checks.length>1)save.textContent="保存本批确认 · "+checks.filter(({box,shared})=>box.checked&&(!shared||shared.checked)).length+"/"+checks.length;
  };
  function checkbox(parent,text){
    const label=el("label",undefined,"check recovery-confirm"),box=el("input");
    box.type="checkbox";box.disabled=state.busy||blocked;box.onchange=validate;
    label.append(box,el("span",text));parent.append(label);return box;
  }
  for(const task of rows){
    if(role&&task.character_id!==role){
      if(task.can_confirm){
        const [checked,shared]=accepted.get(task.confirmation_id)||[false,false];
        checks.push({id:task.confirmation_id,box:{checked},shared:task.shared?{checked:shared}:null});
      }
      continue;
    }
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
      const saved=accepted.get(task.confirmation_id);
      if(saved){box.checked=saved[0];if(shared)shared.checked=saved[1];}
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
