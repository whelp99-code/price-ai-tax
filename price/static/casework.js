'use strict';
// Uses authenticated owner-page helpers; no accounting or approval fields are collected.
let caseworkRenderToken=0;
let bankCompany='', bankSnapshot='';

function bankCard(group, company){
  const card=element('section',undefined,'document'), info=element('div');
  const direction=group.direction==='payment'?'나간 돈':'들어온 돈';
  const won=amount=>amount.toLocaleString('ko-KR')+'원';
  info.append(element('strong',`${group.party} · ${direction} ${group.count}건 · ${won(group.total)}`));
  const details=element('details');
  details.append(element('summary','거래별로 보기 · 선택 변경'));
  const selected=new Set(group.rows);
  const choices=element('div',undefined,'actions'), select=element('select');
  select.setAttribute('aria-label',`${group.party} ${direction}의 용도`);
  select.append(new Option('답을 골라 주세요',''));
  for(const label of group.choices)select.append(new Option(label,label));
  select.value=group.suggestion||'';
  if(group.suggestion)info.append(element('p',`${group.reason} ‘${group.suggestion}’로 골라 두었어요.`,'note'));
  const save=button('',async()=>{
    if(company!==state.company)return;
    const rows=[...selected].map(({id,expected_revision})=>({id,expected_revision}));
    save.disabled=select.disabled=true;
    try{
      const result=await post('/owner/bank-questions',{rows,answer:select.value});
      if(company!==state.company)return;
      const next=result.needs_review?'검토 목록에 남겼습니다.':'답을 바탕으로 필요한 자료를 확인합니다.';
      const feedback=$('#bank-feedback');
      feedback.replaceChildren(element('p',`${result.saved}건을 저장했습니다. ${next} 아직 독립 검토를 받지 않았습니다. 외부 검토자가 처리 규칙을 승인해야 장부에 반영할 수 있습니다.`,'note'));
      feedback.scrollIntoView({block:'nearest'});
      card.remove();
      await renderBusinessFacts();
    }catch(error){
      if(company===state.company)$('#bank-feedback').replaceChildren(element('p',error.message,'error'));
    }finally{select.disabled=false;update();}
  },'primary');
  function update(){
    save.textContent=`${selected.size}건 답변 저장`;
    save.disabled=!selected.size||!select.value||select.disabled;
  }
  for(const row of group.rows){
    const label=element('label',undefined,'check'), check=element('input');
    check.type='checkbox';check.checked=true;
    check.onchange=()=>{if(check.checked)selected.add(row);else selected.delete(row);update();};
    label.append(check,`${row.date} · ${won(row.amount)}`);details.append(label);
  }
  select.onchange=update;update();
  choices.append(select,save);info.append(details);card.append(info,choices);
  return card;
}

function renderBankGroups(groups,company){
  // The home page polls every three seconds. Keep unsaved choices while the rows are unchanged.
  const snapshot=JSON.stringify(groups);
  if(snapshot===bankSnapshot&&bankCompany===company)return;
  if(bankCompany!==company)$('#bank-feedback').replaceChildren();
  bankCompany=company;bankSnapshot=snapshot;
  $('#bank-questions').hidden=!groups.length;
  $('#bank-list').replaceChildren(...groups.map(group=>bankCard(group,company)));
}

async function renderBusinessFacts(){
  const token=++caseworkRenderToken,company=state.company;
  if(!company)return;
  try{
    if(bankCompany!==company)renderBankGroups([],company);
    const bank=state.home.company.role==='owner'?await request(prefix('/owner/bank-questions')):{groups:[]};
    if(token!==caseworkRenderToken||company!==state.company)return;
    renderBankGroups(bank.groups,company);
    let [questionData,eventData]=await Promise.all([request(prefix('/owner/questions')),request(prefix('/owner/events'))]);
    if(questionData.source_changed && state.caseworkResumeFor!==company){
      state.caseworkResumeFor=company;
      try{
        await post('/events/refresh',{});
        if(token!==caseworkRenderToken||company!==state.company)return;
        [questionData,eventData]=await Promise.all([request(prefix('/owner/questions')),request(prefix('/owner/events'))]);
      }catch(error){
        if(company===state.company)showError(error);
        questionData={...questionData,resume_error:error.message||'거래 연결 재개에 실패했습니다.'};
      }
    }
    if(token!==caseworkRenderToken||company!==state.company)return;
    let root=document.querySelector('#event-fact-questions');
    if(!root){root=element('div');root.id='event-fact-questions';document.querySelector('#owner-questions').append(root);}
    root.replaceChildren();
    const count=bank.groups.length+questionData.questions.length+(state.home?.needs_company_confirmation?1:0);
    document.querySelector('#question-count').textContent=count?'('+count+')':'';
    for(const question of questionData.questions){
      const card=element('section',undefined,'panel');card.dataset.question=question.event_id+':'+question.key;
      card.append(element('p',(question.date||'날짜 확인 필요')+' · '+question.counterparty+' · '+(question.gross||'금액 확인 필요')+' '+(question.currency||''),'small'),element('h3',question.text));
      const choices=element('div',undefined,'row');
      for(const [value,label] of Object.entries(question.choices)){
        const choice=button(label,async()=>{
          for(const node of choices.querySelectorAll('button'))node.disabled=true;
          try{
            await post('/events/'+encodeURIComponent(question.event_id)+'/facts',{expected_revision:question.expected_revision,context_hash:question.context_hash,question:question.key,answer:value,idempotency_key:'fact_'+crypto.randomUUID()});
            toast(value==='unknown'?'추측하지 않고 필요한 검토 대상으로 남겼습니다.':'업무 사실을 저장하고 다음 확인을 이어갑니다.');
            await refresh();
          }finally{for(const node of choices.querySelectorAll('button'))node.disabled=false;}
        });
        choices.append(choice);
      }
      card.append(choices);root.append(card);
    }
    if(questionData.review_connection_needed)root.append(element('p',questionData.review_connection_needed+'개 거래는 자료 또는 전문 판단을 확인해야 합니다. 검토 담당자가 연결되지 않은 상태이며 완료로 처리하지 않습니다.','note'));
    if(questionData.source_changed)root.append(element('p',questionData.resume_error||'거래 연결을 다시 열지 못했습니다. 이전 질문은 사용하지 않습니다. 파일을 다시 올리지 않아도 됩니다.','note'));
    const pending=document.querySelector('#pending-summary');
    let events=document.querySelector('#economic-event-summary');
    if(!events){events=element('div');events.id='economic-event-summary';pending.append(events);}
    events.replaceChildren();events.append(element('h3','자료에서 확인한 거래'));
    for(const event of eventData.events.slice(0,60)){
      const node=element('div',undefined,'note');
      const labels={NEEDS_FACTS:'업무 사실 확인 필요',FACTS_READY_ACCOUNTING_REVIEW:'사실 확인됨 · 회계 검토 대기',REVIEW_CONNECTION_NEEDED:'자료·검토 연결 필요',REVIEW_ASSIGNED:'검토 담당자 배정 · 수락 대기',IN_REVIEW:'담당자가 수락하여 검토 중',REVIEW_RESULT_PENDING_ACCOUNTING:'검토 결과 확인 · 회계 반영 전',SOURCE_CHANGED:'자료 변경 확인 중'};
      node.append(element('strong',event.display_counterparty+' · '+(event.values.gross||'금액 미확인')+' '+(event.values.currency||'')),element('p',labels[event.state]||'확인 필요'));
      if(Object.keys(event.facts||{}).length)node.append(element('p','확인한 사실 '+Object.keys(event.facts).length+'개 · 이 사실을 세무 승인으로 사용하지 않습니다.','small'));
      if(event.expert_assignee)node.append(element('p','담당자: '+event.expert_assignee.name+(event.expert_assignee.professional_credential_verified?'':' · 앱 검토 권한이며 세무 자격 검증은 별도입니다.'),'small'));
      events.append(node);
    }
    if(!eventData.events.length)events.append(element('p','자동 읽기 작업이 끝나면 원본과 연결된 거래를 표시합니다.'));
    if(eventData.events.length>60)events.append(element('p','앞의 60개 거래를 표시했습니다. 전체 거래는 원본과 함께 보존됩니다.','small'));
  }catch(error){if(company===state.company)showError(error);}
}
