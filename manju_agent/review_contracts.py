"""Program-owned review semantics and evidence checks, separate from retries."""
import re
from pathlib import Path
from .util import read_json,file_hash
from .util import digest
from .diagnostics import fail

SEMANTICS="independent-dimensions-face-evidence-v1"


def scope_hash(payload):
    context=dict(payload.get('context',{}));policy=dict(payload.get('policy',{}))
    for key in ('supplement','prior_issues','protocol_feedback','review_disagreement','supplement_source','region_evidence'):
        context.pop(key,None)
    policy.pop('supplement',None)
    return digest({**payload,'context':context,'policy':policy})


def dimensions(verdict,context):
    if verdict.decision!='pass':return
    expected={'style_passed':True}
    if context['identity_required']:expected['identity_passed']=True
    if context['state_required']:expected['state_passed']=True
    if context['stage']=='identity':expected.update(person_count=1,face_visible=True)
    errors=[{'field_path':key,'expected':value,'observed':getattr(verdict,key),
             'rule':'风格始终独立检查；无人镜头的身份/服装不适用，不代表风格不适用。' if key=='style_passed' else '适用检查必须有当前证据。'}
            for key,value in expected.items() if getattr(verdict,key)!=value or (isinstance(value,bool) and getattr(verdict,key) is not value)]
    if errors:
        fail('director_review_insufficient','通过结论缺少明确的检查证据：'+ '、'.join(e['field_path'] for e in errors),
             category='review_inconclusive',objects=[e['field_path'] for e in errors],evidence={'validation_errors':errors})


def identity_problems(verdict,basis,frame_count):
    if basis.get('review_semantics')!=SEMANTICS:return []
    expected={s['character_id']:s for s in basis['subjects']};problems=[]
    for subject in verdict.subjects:
        if subject.identity not in {'match','mismatch'}:continue
        comparison=subject.face_comparison
        invalid=[]
        if not expected[subject.character_id].get('identity_sha256'):invalid.append('missing_original_identity')
        texts=[subject.identity_evidence or '',subject.evidence]
        for face in [comparison, *subject.additional_face_comparisons]:
            if not face or face.observability!='clear' or face.face_bbox is None:
                invalid.append('face_not_observable')
                continue
            if not 0<=face.frame_index<frame_count or face.frame_index not in subject.frame_indices:invalid.append('unprovided_face_frame')
            if len({f.feature for f in face.features})<2:invalid.append('missing_comparable_features')
            texts += [x for feature in face.features for x in (feature.reference,feature.result)]
        texts += [i.evidence for i in verdict.issues if i.code=='identity_mismatch' and i.character_id in {None,subject.character_id}]
        proof=' '.join(texts)
        if re.search(r'(?:sha.?256|hash|哈希).{0,20}(?:校验|验证|比对|比较|匹配).{0,12}(?:失败|不符|不匹配|相同|一致|成功)',proof,re.I):
            invalid.append('hash_is_not_face_similarity')
        if re.search(r'\d+(?:\.\d+)?\s*(?:°|×|%)',proof):invalid.append('uncalibrated_face_measurement')
        if invalid:problems.append({'character_id':subject.character_id,'field_path':'subjects.'+subject.character_id+'.face_comparison',
                                    'reasons':invalid,'rule':'只比较原锁定基准与实际可见面部特征；看不清写uncertain，不得以哈希或无测量的数值判断同脸。'})
    return problems


def validate_identity(verdict,basis,frame_count):
    problems=identity_problems(verdict,basis,frame_count)
    if problems:fail('visual_identity_proof','同脸结论缺少可靠的面部观察依据，需要按原基准复核',category='review_inconclusive',
                     objects=[p['field_path'] for p in problems],evidence={'validation_errors':problems})


def known_reparse(store,project,jid,attempt,payload):
    """Exclude only proven receipt copies; unknown/missing history still counts."""
    folder=store.path.resolve().parent.parent/'projects'/project/'assets'/jid
    current=folder/('attempt-'+str(attempt))
    try:
        reuse=read_json(current/'receipt-reuse.json');origin=Path(reuse['origin']).resolve()
        if origin.name!='provider-result.json' or origin.parent.parent!=folder or int(origin.parent.name.split('-')[-1])>=attempt:return False
        marker=read_json(current/'request.json');original=read_json(origin.parent/'request.json')
        return (reuse.get('new_calls')==0 and reuse['sha256']==file_hash(origin)==file_hash(current/'provider-result.json')
                and reuse['source_sha256']==payload['source_sha256']==marker['source_sha256']==original['source_sha256']
                and reuse['context_hash']==marker['context_hash']==original['context_hash'])
    except (OSError,ValueError,TypeError,KeyError):return False
