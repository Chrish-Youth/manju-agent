/* Embedded workspaces inherit the approved director desk. No navigation dialogs. */
"use strict";
const sectionViews=["projects","characters","voice","settings","review"];
let sectionKey="", sectionProject="", sectionCharacter="", sectionLine="", settingsDirty=false, settingsSaving=false;
let settingsBuilt=false, settingsReportKey="", settingsDraft=null;
const sectionTitles={projects:"你的项目",characters:"角色设定",voice:"配音工作台",settings:"制作设置"};
const sectionDescriptions={projects:"每一个故事，都在这里继续。",characters:"查看人物设定、服装与出场镜头。",voice:"按镜头检查台词，试听每一句声音。",settings:"连接模型与本地工作流，配置会保存在这台电脑。"};

function detailHeading(title,subtitle=""){
  const aside=$("section-inspector");aside.replaceChildren();
  const heading=el("div",undefined,"inspector-heading");heading.append(el("h2",title));aside.append(heading);
  const body=el("div",undefined,"section-detail");if(subtitle)body.append(el("p",subtitle,"muted"));aside.append(body);return body;
}
function facts(parent,items){const dl=el("dl",undefined,"detail-facts");for(const [label,value]of items)dl.append(el("dt",label),el("dd",value||"未设置"));parent.append(dl);}
function emptySection(title,copy,action,label){const node=el("div",undefined,"section-empty");node.append(icon(view==="characters"?"person":view==="voice"?"music":"folder"),el("h2",title),el("p",copy));if(action)node.append(button(label,action));$("section-body").append(node);}
function selectedRow(row,active){row.classList.toggle("selected",active);row.setAttribute("aria-pressed",String(active));}
function resetSection(){sectionKey="";settingsBuilt=false;settingsReportKey="";sectionProject="";sectionCharacter="";sectionLine="";}
async function flushScript(){
  clearTimeout(draftTimer);if(!formDirty)return true;
  try{await api("draft",form());formDirty=false;return true;}catch(e){error(e.message);return false;}
}
async function openProject(project){
  if(state.busy||!await flushScript())return;
  if(await perform("project",{id:project.id})){loadForm(state.form);selected=state.selected;inspectorKey=previewKey=stripKey="";resetSection();await changeView(state.shots.length?"storyboard":"script");}
}
async function newProject(){
  if(state.busy||!await flushScript())return;
  if(await perform("new")){loadForm(state.form);selected=0;inspectorKey=previewKey=stripKey="";resetSection();await changeView("script");}
}
function buildProjects(){
  const items=state.projects,body=$("section-body");
  if(!items.some(p=>p.id===sectionProject))sectionProject=items.some(p=>p.id===state.project_id)?state.project_id:items[0]?.id||"";
  const create=button("新建漫剧",newProject,"primary");create.prepend(icon("plus"));create.disabled=state.busy;$("section-actions").append(create);
  if(!items.length){emptySection("开始你的第一部漫剧","放入一个故事，再把它变成画面与声音。",newProject,"放入剧本");detailHeading("项目详情","创建项目后，制作进度与成片会显示在这里。");return;}
  const list=el("div",undefined,"project-list");list.setAttribute("aria-label","本机项目");
  for(const project of items){
    const row=button("",()=>{sectionProject=project.id;sectionKey="";renderSection();},"workspace-project");selectedRow(row,project.id===sectionProject);
    const art=el("span",undefined,"project-art");if(project.id===state.project_id&&state.shots.find(s=>s.image)){const image=el("img");image.src=state.shots.find(s=>s.image).image;image.alt="";art.append(image);}else art.append(icon("clap"));
    const content=el("span",undefined,"project-info");content.append(el("strong",project.name),el("span",`${project.seconds} 秒 · ${project.aspect}`),el("small",project.id===state.project_id?"当前打开的项目":"保存在本机"));
    row.append(art,content,el("span",project.stage,"project-stage"));list.append(row);
  }
  body.append(list);
  const p=items.find(p=>p.id===sectionProject),detail=detailHeading("项目详情");detail.append(el("h3",p.name));
  facts(detail,[["目标时长",p.seconds+" 秒"],["画幅",p.aspect],["制作状态",p.stage]]);
  if(p.id===state.project_id)detail.append(el("p",`画面 ${state.image_count}/${state.shots.length} · 配音 ${state.voice_count}/${state.voice_total}`,"muted"));
  const open=button(p.id===state.project_id?"继续当前项目":"打开项目",()=>openProject(p),"primary");open.disabled=state.busy;detail.append(open);
  detail.append(el("p","项目的剧本、分镜和已生成素材会保留。","detail-note"));
}
function characterShots(character){return state.shots.filter(s=>s.characters.some(c=>c.character_id===character.character_id));}
function buildCharacters(){
  if(libraryMode){buildLibrary();return;}
  if(state.character_lock_enabled){buildCasting();return;}
  if(state.characters.length){const enable=button("启用角色版本锁定（迁移副本）",()=>perform("enable-casting",{},"已创建锁定流程副本，原分镜与成片保留"),"primary");enable.disabled=state.busy;$("section-actions").append(enable);}
  $("section-actions").append(button("参考素材库",()=>{libraryMode=true;sectionKey="";renderSection();}));
  if(!state.characters.length){emptySection("人物还未登场","先生成分镜，角色的外貌、服装和出场镜头就会出现在这里。",()=>changeView("script"),"查看剧本");detailHeading("角色详情","人物设定来自当前项目的分镜。");return;}
  if(!state.characters.some(c=>c.character_id===sectionCharacter))sectionCharacter=state.characters[0].character_id;
  const layout=el("div",undefined,"character-layout"),roster=el("div",undefined,"character-roster");roster.setAttribute("aria-label","角色列表");
  for(const c of state.characters){const row=button("",()=>{sectionCharacter=c.character_id;sectionKey="";renderSection();},"roster-row");selectedRow(row,c.character_id===sectionCharacter);row.append(icon("person"),el("strong",c.name),el("small",characterShots(c).length+" 个镜头"));roster.append(row);}
  const c=state.characters.find(c=>c.character_id===sectionCharacter),shots=characterShots(c),scene=el("div",undefined,"character-scene"),art=el("div",undefined,"character-art");
  const source=shots.find(s=>s.image);
  if(source){const img=el("img");img.src=source.image;img.alt=c.name+"的出场镜头";art.append(img,el("span",`镜头 ${String(source.index).padStart(2,"0")} · 角色出场画面`,"character-caption"));}else{art.append(icon("person"),el("p","角色画面待制作","muted"));}
  scene.append(art);const appearances=el("div",undefined,"appearance-links");for(const s of shots){const b=button(`镜头 ${String(s.index).padStart(2,"0")}`,async()=>{await selectShot(s.index-1);await changeView("storyboard");});appearances.append(b);}scene.append(appearances);layout.append(roster,scene);$("section-body").append(layout);
  const detail=detailHeading(c.name);detail.append(el("h3","外貌设定"),el("p",c.appearance));
  detail.append(el("h3","服装"));for(const outfit of c.outfits)detail.append(el("p",outfit.description));
  detail.append(el("h3","角色音色"),el("p",state.settings.voices[c.voice_id]||c.voice_id||"尚未配置","voice-id"));
  detail.append(el("h3","质检参考画面"));
  if(c.reference){const reference=el("img");reference.src=c.reference;reference.alt=c.name+"的质检参考";reference.className="quality-reference";detail.append(reference);}else detail.append(el("p","选择你认可的出场画面，用于后续镜头的人物比对。","muted"));
  const available=shots.filter(s=>s.image&&!s.stale),referenceChoice=el("select");referenceChoice.setAttribute("aria-label","角色参考镜头");referenceChoice.className="quality-reference-choice";
  for(const s of available){const option=el("option",`镜头 ${String(s.index).padStart(2,"0")} · ${s.framing}`);option.value=s.shot_id;referenceChoice.append(option);}
  if(available.length){detail.append(referenceChoice);const set=button("将所选画面设为参考",()=>perform("set-reference",{character_id:c.character_id,shot_id:referenceChoice.value},"角色参考已保存，后续制作会重新检查相关画面"));set.disabled=state.busy;referenceChoice.disabled=state.busy;detail.append(set);}
  if(c.reference){const clear=button("清除角色参考",()=>perform("clear-reference",{character_id:c.character_id},"角色参考已清除"));clear.disabled=state.busy;detail.append(clear);}
  detail.append(el("p","这里的参考用于质检。生成参考请在参考素材库收录，随后在镜头的“生成路线与参考”里绑定并选择参考生成路线。","detail-note"));
  detail.append(button("查看角色配音",()=>{sectionLine=state.shots.flatMap(s=>s.lines).find(l=>l.speaker_id===c.character_id)?.line_id||"";changeView("voice");}));
}
function buildVoice(){
  const lines=state.shots.flatMap(s=>s.lines.map(l=>({...l,shot_index:s.index}))),body=$("section-body");
  if(!lines.some(l=>l.line_id===sectionLine))sectionLine=lines[0]?.line_id||"";
  if(!lines.length){emptySection("还没有台词","生成分镜后，在这里逐句试听角色配音。",()=>changeView("script"),"查看剧本");detailHeading("配音详情",state.settings.tts_model||"配音模型尚未配置");return;}
  const list=el("div",undefined,"voice-list");
  for(const l of lines){
    const row=el("article",undefined,"workspace-voice"+(l.line_id===sectionLine?" selected":"")),heading=el("div",undefined,"voice-heading");
    const select=button(l.speaker,()=>{sectionLine=l.line_id;sectionKey="";renderSection();},"voice-speaker");select.setAttribute("aria-label","查看"+l.speaker+"的配音详情");select.setAttribute("aria-pressed",String(l.line_id===sectionLine));heading.append(select,el("span",`镜头 ${String(l.shot_index).padStart(2,"0")}`,"muted"),el("span",l.audio?"已生成":"待制作",l.audio?"voice-ready":"muted"));row.append(heading,el("p",l.text,"voice-dialogue"));
    if(l.audio){const audio=el("audio");audio.controls=true;audio.preload="metadata";audio.src=l.audio;audio.setAttribute("aria-label",l.speaker+"的配音");audio.onplay=()=>{for(const other of body.querySelectorAll("audio"))if(other!==audio)other.pause();};row.append(audio);}else row.append(el("p","制作后可以试听这一句台词。","muted"));
    const actions=el("div",undefined,"voice-row-actions"),locate=button("查看镜头",async()=>{await selectShot(l.shot_index-1);await changeView("storyboard");});actions.append(locate);row.append(actions);list.append(row);
  }
  body.append(list);
  const line=lines.find(l=>l.line_id===sectionLine),detail=detailHeading("配音详情");detail.append(el("h3",line.speaker));
  const character=state.characters.find(c=>c.character_id===line.speaker_id);facts(detail,[["所在镜头",String(line.shot_index).padStart(2,"0")],["配音模型",state.settings.tts_model],["音色",state.settings.voices[character?.voice_id]||character?.voice_id],["状态",line.audio?"已生成，可试听":"等待制作"]]);
  detail.append(el("p",line.text,"selected-dialogue"));const redo=button("重做这句配音",()=>start("regenerate-voice",{line_id:line.line_id},true));redo.prepend(icon("refresh"));redo.disabled=state.busy;detail.append(redo,el("p","重做只更新这句配音，随后重新合成视频。当前 CosyVoice 使用音色的默认语调。","detail-note"));
}
function settingField(parent,label,id,value,options={}){
  const field=el("label",undefined,"setting-field"),input=el(options.multiline?"textarea":"input");input.id=id;input.value=value??"";if(!options.multiline)input.type=options.password?"password":"text";input.autocomplete="off";input.spellcheck=false;
  if(options.multiline){input.rows=4;input.maxLength=10000;}else input.maxLength=options.password?512:2000;
  if(options.placeholder)input.placeholder=options.placeholder;field.append(el("span",label),input);if(options.note)field.append(el("small",options.note));parent.append(field);input.oninput=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";$("save-settings").disabled=state.busy||settingsSaving;};return input;
}
function settingsGroup(title,copy){const group=el("section",undefined,"settings-group"),heading=el("div");heading.append(el("h2",title),el("p",copy,"muted"));group.append(heading);$("section-body").append(group);return group;}
function buildSettings(){
  if(settingsBuilt)return;settingsBuilt=true;const s=state.settings;
  const cloud=settingsGroup("阿里云百炼","编剧与配音共用本机配置。");
  settingField(cloud,"API 地址","setting-base",s.base_url,{placeholder:"填写百炼 API 根地址"});
  const models=el("div",undefined,"setting-columns");settingField(models,"编剧模型","setting-llm",s.llm_model);settingField(models,"配音模型","setting-tts",s.tts_model);cloud.append(models);
  settingField(cloud,"API 密钥","setting-key","",{password:true,placeholder:s.key_present?"已配置 · 留空保留原密钥":"粘贴 API 密钥",note:"保存后可直接用于下一次制作；不会回显已保存的密钥。"});
  const local=settingsGroup("本地 ComfyUI","保持 ComfyUI 运行，沿用已登记的工作流。");settingField(local,"服务地址","setting-comfy",s.comfy_url);
  facts(local,[["图片工作流",s.image_workflow],["视频工作流",s.video_workflow]]);
  const voices=settingsGroup("角色音色","角色名或音色别名，对应系统音色 ID。");
  settingField(voices,"音色映射（JSON）","setting-voices",JSON.stringify(s.voices,null,2),{multiline:true,note:"修改映射后，下一次制作会使用新音色。已有配音需重做后更新。"});
  const advanced=el("details",undefined,"settings-advanced");advanced.append(el("summary","高级配音连接"));settingField(advanced,"CosyVoice WebSocket 地址","setting-ws",s.tts_ws_url,{placeholder:"留空时由阿里官方 API 地址推导"});voices.append(advanced);
  const quality=settingsGroup("画面质检与修复","手动流程按下面的模式检查；自主流程始终检查各制作阶段并按预算返工。视觉 API 会发送图片并产生模型调用费用。");
  const modeField=el("label",undefined,"setting-field"),mode=el("select");mode.id="setting-quality-mode";modeField.append(el("span","检查模式"),mode);quality.append(modeField);
  for(const [value,label]of [["off","关闭"],["review","只检查，人工确认问题"],["repair","检查并自动修复一次"]]){const option=el("option",label);option.value=value;mode.append(option);}mode.value=s.quality.enabled?(s.quality.auto_repair?"repair":"review"):"off";
  mode.onchange=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";};
  settingField(quality,"视觉检查模型","setting-quality-model",s.quality.vision_model,{placeholder:"填写支持图片输入的百炼模型 ID",note:"与编剧共用百炼地址和密钥；用于关键帧检查、可选视频抽帧检查及看图重写 H3 提示词，不验证配音内容或口型。"});
  const budgets=el("div",undefined,"setting-columns");const calls=settingField(budgets,"项目累计检查次数上限","setting-quality-calls",s.quality.max_review_calls),repairs=settingField(budgets,"项目累计自动重做上限","setting-quality-repairs",s.quality.max_project_repairs);calls.type=repairs.type="number";calls.min="1";calls.max="1000";repairs.min="0";repairs.max="200";calls.step=repairs.step="1";quality.append(budgets);
  buildProductionSettings();
  const autonomy=settingsGroup("自主导演预算","新项目默认自主制作。这里的预算在项目首次运行时固定，重启、换 seed 和生成新版本不会重置。自主模式始终使用视觉检查模型，上面的关闭仅适用于手动流程。");
  const caps=el("div",undefined,"setting-columns");
  for(const [field,label]of [["max_model_calls","模型调用上限"],["max_gpu_tasks","GPU 任务上限"],["max_repairs_per_problem","每个问题返工上限"],["max_repairs_per_shot","每镜头返工上限"],["max_episode_repairs","整集返工上限"],["max_runtime_seconds","累计执行秒数"]]){const input=settingField(caps,label,"autonomy-"+field,s.autonomy[field]);input.type="number";input.min=field==="max_runtime_seconds"?"10":"0";input.step="1";}autonomy.append(caps);
  const degraded=el("label",undefined,"check"),allow=el("input");allow.type="checkbox";allow.id="autonomy-defects";allow.checked=s.autonomy.allow_defective_delivery;allow.onchange=()=>{settingsDirty=true;$("settings-save-note").textContent="有未保存的设置";};degraded.append(allow,el("span","预算耗尽后允许交付带已证实本地生成缺陷的结果"));autonomy.append(degraded,el("p","缺陷会逐镜列出，身份未达标仍记为失败。输入错误、未知提交和根因不明的问题不能放行。","muted"));
  if(settingsDraft){for(const [id,value]of Object.entries(settingsDraft)){if($(id)){if($(id).type==="checkbox")$(id).checked=value;else $(id).value=value;}}settingsDraft=null;}
}
async function saveSettings(){
  if(state.busy||settingsSaving)return;
  let voices;try{voices=JSON.parse($("setting-voices").value);if(!voices||Array.isArray(voices)||typeof voices!=="object")throw Error();}catch(e){error("音色映射需要是 JSON 对象，例如 {\"female_young\":\"longxiaochun\"}。");$("setting-voices").focus();return;}
  settingsSaving=true;$("save-settings").disabled=true;
  const mode=$("setting-quality-mode").value;
  const values={base_url:$("setting-base").value.trim(),llm_model:$("setting-llm").value.trim(),tts_model:$("setting-tts").value.trim(),comfy_url:$("setting-comfy").value.trim(),tts_ws_url:$("setting-ws").value.trim(),voices,quality:{enabled:mode!=="off",auto_repair:mode==="repair",vision_model:$("setting-quality-model").value.trim(),max_review_calls:Number($("setting-quality-calls").value),max_project_repairs:Number($("setting-quality-repairs").value)}};
  const keyInput=$("setting-key"),key=keyInput.value.trim();if(key)values.api_key=key;
  Object.assign(values,productionSettings());values.quality={...values.quality,...videoQualitySettings()};
  values.autonomy={allow_defective_delivery:$("autonomy-defects").checked};for(const field of ["max_model_calls","max_gpu_tasks","max_repairs_per_problem","max_repairs_per_shot","max_episode_repairs","max_runtime_seconds"])values.autonomy[field]=Number($("autonomy-"+field).value);
  try{
    await api("settings",values);keyInput.value="";if(settingsDraft)settingsDraft["setting-key"]="";settingsDirty=false;await refresh();
    if($("setting-key")){$("setting-key").value="";$("setting-key").placeholder=state.settings.key_present?"已配置 · 留空保留原密钥":"粘贴 API 密钥";}
    if($("settings-save-note"))$("settings-save-note").textContent="设置已保存到本机";
    toast("设置已保存，下一次制作生效");
  }catch(e){error(e.message);}finally{settingsSaving=false;if(view==="settings"&&$("save-settings"))renderSettingsStatus();}
}
function renderSettingsStatus(){
  for(const input of $("section-body").querySelectorAll("input,textarea,select"))input.disabled=state.busy||settingsSaving;
  $("save-settings").disabled=state.busy||settingsSaving;$("settings-check").disabled=state.busy||settingsSaving;
  const key=JSON.stringify([state.busy,state.phase,state.comfy,state.report,state.settings.key_present]);if(key===settingsReportKey)return;settingsReportKey=key;
  const detail=detailHeading("连接与检查");
  facts(detail,[["ComfyUI",{connected:"已连接",disconnected:"未连接",checking:"检查中"}[state.comfy]],["API 密钥",state.settings.key_present?"已在本机配置":"尚未填写"],["环境检查",state.busy?state.phase:state.report?(state.report.ok?"检查通过":"需要处理"):"尚未检查"]]);
  if(state.report){const report=el("details",undefined,"inline-report");report.append(el("summary","查看检查详情"),el("pre",JSON.stringify(state.report.report,null,2),"report-view"));detail.append(report);}
  detail.append(el("p","环境检查不调用付费模型。API 权限会在实际制作时验证。","detail-note"));
}
function renderSection(){
  if(!state||!sectionViews.includes(view))return;
  if(view==="review"){if($("section-body").dataset.view==="settings")rememberSettingsDraft();renderHumanReview();return;}
  $("section-title").textContent=view==="characters"&&state.character_lock_enabled&&!libraryMode?"角色定妆":sectionTitles[view];$("section-description").textContent=view==="characters"&&state.character_lock_enabled&&!libraryMode?"每个人物定妆一次，所有出场镜头自动引用；换装时再确认服装状态。":sectionDescriptions[view];
  if(view==="settings"){
    if($("section-body").dataset.view!==view){$("section-body").replaceChildren();$("section-actions").replaceChildren();$("section-body").dataset.view=view;settingsBuilt=false;settingsReportKey="";}
    buildSettings();
    if(!$("save-settings")){const note=el("span",settingsDirty?"有未保存的设置":"本机配置","settings-save-note");note.id="settings-save-note";const save=button("保存设置",saveSettings,"primary");save.id="save-settings";const check=button("检查环境",async()=>{if(settingsDirty){toast("请先保存设置，再检查环境");return;}await perform("doctor");});check.id="settings-check";$("section-actions").append(note,check,save);}
    renderSettingsStatus();return;
  }
  // Preserve an unfinished settings form when switching tools; its values live in this draft.
  if($("section-body").dataset.view==="settings")rememberSettingsDraft();
  const currentKey=()=>JSON.stringify([view,libraryMode,librarySelected,state.library,state.audio_tracks,state.project_id,sectionProject,sectionCharacter,sectionLine,state.busy,state.projects,state.characters,state.casting_tasks,state.casting_blocker,state.shots,state.settings.voices,state.settings.tts_model]);
  const key=currentKey();
  if(key===sectionKey&&$("section-body").dataset.view===view)return;sectionKey=key;$("section-body").replaceChildren();$("section-actions").replaceChildren();$("section-body").dataset.view=view;
  ({projects:buildProjects,characters:buildCharacters,voice:buildVoice}[view])();
  if(view==="voice")buildAudioTracks();
  sectionKey=currentKey();
}
function rememberSettingsDraft(){if(!settingsBuilt)return;settingsDraft={};for(const input of $("section-body").querySelectorAll("input,textarea,select"))settingsDraft[input.id]=input.type==="checkbox"?input.checked:input.value;settingsBuilt=false;}
