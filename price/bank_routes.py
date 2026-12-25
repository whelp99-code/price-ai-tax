"""Owner testimony is separate from the rule workbench."""
from fastapi import Depends
from .auth import Actor
from .autopolicies import PolicyAction, PolicyReview
from .bank_entries import BankDetail, NatureAnswer, choices, record_detail
from .bank_rules import BankRule, BankRules
from .bank_questions import GroupAnswer, groups, save_group


def register_bank_routes(app, service, actor_dependency):
    rules = BankRules(service, posting_enabled=False)
    prefix = '/api/companies/{company}'

    @app.get(prefix + '/owner/bank-questions')
    def questions(company: str, a: Actor = Depends(actor_dependency)):
        with service.db.connect() as c:
            c.execute('BEGIN')
            service.auth.guard(c, a, company, ('owner',))
            return {'groups': groups(service, c, company)}

    @app.post(prefix + '/owner/bank-questions')
    def answer_group(company: str, data: GroupAnswer, a: Actor = Depends(actor_dependency)):
        return save_group(service, a, company, data)

    @app.get(prefix + '/bank-natures')
    def natures(company: str, a: Actor = Depends(actor_dependency)):
        with service.db.connect() as c:
            service.auth.guard(c, a, company)
            return {direction: choices(direction) for direction in ('payment', 'receipt')}

    @app.post(prefix + '/transactions/{ident}/bank-nature')
    def answer(company: str, ident: str, data: NatureAnswer, a: Actor = Depends(actor_dependency)):
        tx = service.record_bank_nature(a, company, ident, data)
        return {'id': ident, 'revision': tx['revision'], 'answer': choices(tx['direction'])[data.value]}

    @app.post(prefix + '/transactions/{ident}/bank-detail')
    def detail(company: str, ident: str, data: BankDetail, a: Actor = Depends(actor_dependency)):
        return record_detail(service, a, company, ident, data)

    @app.get(prefix + '/bank-rules')
    def listing(company: str, a: Actor = Depends(actor_dependency)):
        with service.db.connect() as c:
            service.auth.guard(c, a, company, ('owner', 'preparer', 'reviewer'))
            return {'rules': service.db.list(c, company, rules.kind), 'execution_enabled': False}

    @app.post(prefix + '/bank-rules', status_code=201)
    def create(company: str, data: BankRule, a: Actor = Depends(actor_dependency)):
        return rules.create(a, company, data)

    @app.post(prefix + '/bank-rules/{ident}/review')
    def review(company: str, ident: str, data: PolicyReview, a: Actor = Depends(actor_dependency)):
        return rules.review(a, company, ident, data)

    @app.post(prefix + '/bank-rules/{ident}/activate')
    def activate(company: str, ident: str, data: PolicyAction, a: Actor = Depends(actor_dependency)):
        return rules.activate(a, company, ident, data)

    @app.post(prefix + '/bank-rules/{ident}/revoke')
    def revoke(company: str, ident: str, data: PolicyAction, a: Actor = Depends(actor_dependency)):
        return rules.revoke(a, company, ident, data)

    @app.post(prefix + '/bank-drafts/{ident}/execute')
    def execute(company: str, ident: str, data: PolicyAction, a: Actor = Depends(actor_dependency)):
        return rules.execute(a, company, ident, data)
