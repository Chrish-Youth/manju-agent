"""Identify matching review inputs and reused receipts."""
from pathlib import Path
from .util import read_json,file_hash
from .util import digest

SEMANTICS="independent-dimensions-face-evidence-v1"


def scope_hash(payload):
    context=dict(payload.get('context',{}));policy=dict(payload.get('policy',{}))
    for key in ('supplement','prior_issues','protocol_feedback','review_disagreement','supplement_source','region_evidence'):
        context.pop(key,None)
    policy.pop('supplement',None)
    return digest({**payload,'context':context,'policy':policy})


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
