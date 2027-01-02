'use strict';
/* First owner page. Every figure opens the rows it came from. */
(() => {
  let generation = 0;
  let asking = null;  // One question box per session and company, so new figures never wipe what is typed or answered.
  // Everyday words for the account names; the accountant's names stay in the other pages.
  const PLAIN = {
    revenue: '판 금액', cost_of_sales: '물건과 용역을 사 온 값', payroll_expense: '급여', welfare_expense: '식대와 직원 복지',
    social_insurance_expense: '4대 보험', entertainment_expense: '접대', depreciation_expense: '장비값 중 올해 몫',
    supplies_expense: '소모품', vehicle_expense: '차량', travel_expense: '출장과 교통', commission_expense: '수수료',
    insurance_expense: '보험', communication_expense: '통신', building_expense: '사무실', interest_income: '받은 이자',
    accrued_expense: '아직 안 낸 비용', card_vat_credit: '카드 쓴 것 중 돌려받는 부가세', vat_settled_less: '신고 때 덜 낸 부가세(추정)', private: '개인 지출로 보이는 것',
    unknown: '용도를 모르는 지출',
  };
  const won = value => value === null || value === undefined ? '확인 필요' : Number(value).toLocaleString('ko-KR') + '원';
  const day = text => { const [, m, d] = text.split('-'); return Number(m) + '월 ' + Number(d) + '일'; };
  const line = (left, right) => {
    const node = element('div', undefined, 'line');
    node.append(element('span', left), element('span', right, 'amount'));
    return node;
  };
  function card(title, amount, note, className = '') {
    const node = element('section', undefined, 'card ' + className);
    node.append(element('h2', title), element('strong', amount, 'big'));
    if (note) node.append(element('p', note, 'muted'));
    return node;
  }
  function fold(label, amount, fill) {
    const item = element('li');
    const open = button('', async () => {
      if (rows.childElementCount === 0) await fill(rows);
      rows.hidden = !rows.hidden;
      open.setAttribute('aria-expanded', String(!rows.hidden));
    });
    open.replaceChildren(element('span', label), element('span', amount, 'amount'));
    open.setAttribute('aria-expanded', 'false');
    const rows = element('div', undefined, 'rows');
    rows.hidden = true;
    item.append(open, rows);
    return item;
  }
  function sources(rows, result) {
    for (const row of result.rows) rows.append(line(`${day(row.date)} ${row.party || '이름 없음'} · ${row.what}`, won(row.amount)));
    if (result.count > result.rows.length) rows.append(element('p', `금액이 큰 ${result.rows.length}건만 보여 드립니다. 모두 ${result.count}건입니다.`, 'muted'));
    if (!result.count) rows.append(element('p', '이 숫자에 연결된 거래가 없습니다.', 'muted'));
  }
  const TYPES = { unbilled_sale: '계산서를 끊을 매출', unbilled_cost: '계산서를 받을 매입', planned_receipt: '들어올 돈', planned_payment: '나갈 돈', accrued_cost: '아직 안 낸 비용' };
  // Every change is saved first, then the figures are read again.
  async function save(path, body, done) {
    await post(path, body);
    const root = $('#view-money');
    root.querySelector('.working')?.remove();
    root.prepend(element('p', done + ' 금액을 다시 계산하고 있습니다.', 'working'));
    root.querySelector('.working').setAttribute('role', 'status');
    await refreshMoney();
  }
  function dayInput(value, label) {
    const input = element('input');
    input.type = 'date'; input.required = true; input.value = value || ''; input.setAttribute('aria-label', label);
    return input;
  }
  function payDay(title, bills) {
    const form = element('form', undefined, 'payday'), input = dayInput('', title), send = element('button', title, 'quiet');
    send.type = 'submit';
    form.append(input, send);
    form.addEventListener('submit', async event => {
      event.preventDefault(); send.disabled = true;
      try { await save('/owner/paydays', { invoice_ids: bills, date: input.value }, '날짜를 저장했습니다.'); } catch (error) { showError(error); send.disabled = false; }
    });
    return form;
  }
  function confirmCard(data) {
    if (!data.to_confirm.length) return null;
    const node = element('section', undefined, 'card note');
    node.append(element('h2', '같은 건인지 확인해 주세요'));
    for (const q of data.to_confirm) {
      const box = element('div', undefined, 'asked'), answer = (same, done) => () => save(`/owner/plans/${encodeURIComponent(q.fact_id)}/bill`, { invoice_id: q.invoice_id, same, expected_revision: q.revision }, done);
      box.append(element('p', `알려 주신 '${q.party}' ${won(q.supply)}과 ${day(q.date)} ${q.company} 계산서 ${won(q.net)}이 같은 건인가요? (부가세 뺀 금액)`),
        element('p', q.once ? '답해 주실 때까지 한 번만 셉니다.' : '금액이 많이 달라 지금은 따로 셉니다.', 'muted'));
      const chips = element('div', undefined, 'chips');
      chips.append(button('같은 건이에요', answer(true, '같은 건으로 기록했습니다.')), button('다른 건이에요', answer(false, '다른 건으로 기록했습니다.')));
      box.append(chips);
      node.append(box);
    }
    return node;
  }
  function planForm(data, plan, close) {
    const form = element('form', undefined, 'plan'), pick = (label, input) => { const box = element('label', label); box.append(input); return box; };
    const type = element('select'), party = element('input'), amount = element('input'), tax = element('select'), when = dayInput(plan?.date, '날짜');
    for (const key of plan ? [plan.type] : Object.keys(TYPES).filter(key => key !== 'accrued_cost')) { const option = element('option', TYPES[key]); option.value = key; type.append(option); }
    for (const [value, text] of [['add', '부가세 별도'], ['in', '부가세 포함'], ['none', '부가세 없음']]) { const option = element('option', text); option.value = value; tax.append(option); }
    type.disabled = Boolean(plan); party.required = amount.required = true; party.maxLength = 120; party.value = plan?.party || '';
    amount.inputMode = 'numeric'; amount.placeholder = '예: 1,000,000'; amount.value = plan ? Number(plan.supply + (plan.type.startsWith('planned') ? plan.tax : 0)).toLocaleString('ko-KR') : '';
    const billed = () => !type.value.startsWith('planned'), taxes = pick('부가세', tax);
    // Money that moves has its VAT inside; only work to be billed has one of its own.
    const shape = () => { taxes.hidden = !billed(); party.placeholder = billed() ? '예: 거래처 이름과 공사 이름' : '예: 거래처 이름'; };
    tax.value = plan && !plan.tax ? 'none' : 'add'; type.addEventListener('change', shape); shape();
    const send = element('button', plan ? '고치기' : '넣기', 'primary'); send.type = 'submit';
    const bar = element('div', undefined, 'chips'); bar.append(send, button('닫기', close));
    form.append(pick('종류', type), pick('거래처나 내용', party), pick('금액', amount), taxes, pick('날짜', when), bar);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const digits = amount.value.replace(/[,\s원]/g, '');
      if (!/^[1-9]\d{0,12}$/.test(digits)) { showError(new Error('금액은 숫자로 적어 주세요.')); amount.focus(); return; }
      const sum = Number(digits), supply = billed() && tax.value === 'in' ? Math.round(sum / 1.1) : sum;
      const body = { party: party.value.trim(), date: when.value, supply, tax: !billed() || tax.value === 'none' ? 0 : tax.value === 'in' ? sum - supply : plan && plan.tax && sum === plan.supply ? plan.tax : Math.floor(sum / 10) };
      send.disabled = true;
      try {
        if (plan) await save('/owner/plans/' + encodeURIComponent(plan.id), { ...body, expected_revision: plan.revision }, '고쳤습니다.');
        else await save('/owner/plans', { ...body, type: type.value }, '넣었습니다.');
      } catch (error) { showError(error); send.disabled = false; }
    });
    return form;
  }
  function planCard(data) {
    const node = element('section', undefined, 'card plans'), list = element('ul'), place = element('div');
    const show = plan => { place.replaceChildren(planForm(data, plan, () => place.replaceChildren())); place.querySelector('input, select')?.focus(); };
    node.append(element('h2', '예정 거래'), element('p', '아직 계산서나 통장에 없는 일을 적어 두면 이익, 세금과 예상 잔액에 넣습니다.', 'muted'));
    const bar = element('div', undefined, 'chips'); bar.append(button('새로 넣기', () => show(null), 'primary'));
    node.append(bar, place);
    const over = element('ul'), ended = data.plans.filter(plan => plan.void || plan.done || plan.billed >= plan.supply);
    for (const plan of data.plans) {
      const row = element('li'), bills = !plan.type.startsWith('planned'), rest = plan.supply - plan.billed;
      row.append(line(`${day(plan.date)} ${plan.party}`, won(plan.supply + (bills ? 0 : plan.tax))));
      const foot = element('div', undefined, 'foot');
      foot.append(element('p', TYPES[plan.type] + (!bills ? '' : plan.tax ? ' · 부가세 별도' : plan.type === 'accrued_cost' ? '' : ' · 부가세 없음')
        + (plan.void ? ' · 계산서가 취소됨' : plan.billed ? (rest ? ` · 계산서 ${won(plan.billed)} 들어옴, ${won(rest)} 남음` : ' · 계산서 들어옴') : plan.done ? ' · 통장에서 확인됨' : ''), 'muted'));
      const acts = element('div', undefined, 'acts');
      if (!plan.void) acts.append(button('고치기', () => show(plan)));
      acts.append(button('빼기', async () => { if (window.confirm(`'${plan.party}' 예정 거래를 뺄까요? 기록은 남습니다.`)) await save(`/owner/plans/${encodeURIComponent(plan.id)}/withdraw`, { expected_revision: plan.revision }, '뺐습니다.'); }));
      foot.append(acts);
      row.append(foot);
      (ended.includes(plan) ? over : list).append(row);
    }
    if (!data.plans.length) node.append(element('p', '적어 둔 예정 거래가 없습니다.', 'muted'));
    node.append(list);
    if (ended.length) {  // Already in the ledger: kept to look at, out of the way.
      const more = element('ul'), rows = fold('계산서나 통장에서 확인된 것', ended.length + '건', () => {});
      rows.querySelector('.rows').append(over);
      more.append(rows);
      node.append(more);
    }
    return node;
  }
  function profitCard(title, part, note, year) {
    const node = card(title, won(part.profit), note), lines = element('ul');
    const query = year ? '?year=' + year : '';
    for (const row of part.lines) lines.append(fold(PLAIN[row.code] || row.name, won(row.amount), async rows => sources(rows, await request(prefix('/owner/money/lines/' + encodeURIComponent(row.code) + query)))));
    node.append(lines);
    return node;
  }
  function closingCard(data) {
    const past = data.closing;
    if (!past) return null;
    const range = past.corporate_tax.range, node = profitCard(`${past.year}년 결산 이익 (예상)`, past, '4월까지, 그 뒤에도 법인세가 남아 있으면 낼 때까지 보여 드립니다. ' + past.assumptions.join(' '), past.year);
    const tax = line('법인세와 지방소득세 (예상)', won(past.corporate_tax.total)), notes = [tax];
    if (range) notes.push(element('p', `용도를 모르는 지출에 따라 ${won(range.low)}에서 ${won(range.high)} 사이입니다.`, 'muted'));
    node.querySelector('.big').after(...notes);
    return node;
  }
  function owed(title, side, late) {
    const node = card(title, won(side.total), late);
    const list = element('ul');
    for (const party of side.parties) {
      list.append(fold(party.party, won(party.total), rows => {
        for (const bill of party.invoices) {
          rows.append(line((bill.date ? day(bill.date) + ' 계산서' : '작년에서 넘어온 금액') + (bill.open < bill.total ? ` ${won(bill.total)} 중 남은 돈` : ''), won(bill.open)));
          for (const paid of bill.payments) rows.append(line(`  ${day(paid.date)} ${paid.how === 'amendment' || paid.how === 'reduction' ? '수정계산서로 줄어듦' : paid.how === 'card' ? '카드로 냄' : '통장에서 확인'}`, won(paid.amount)));
        }
        const bills = party.invoices.filter(bill => bill.date).map(bill => bill.id);
        if (bills.length) rows.append(payDay(title === '받을 돈' ? '받을 날 정하기' : '지급일 정하기', bills));
      }));
    }
    if (!side.parties.length) node.append(element('p', side.total === null ? '아직 기록이 없습니다.' : '남은 금액이 없습니다.', 'muted'));
    node.append(list);
    if (side.told.amount) node.append(element('p', title === '받을 돈' ? `계산서를 아직 끊지 않았지만 알려 주신 ${won(side.told.amount)}은 넣지 않았습니다.` : `계산서가 오지 않았지만 알려 주신 비용 ${won(side.told.amount)}은 넣지 않았습니다.`, 'muted'));
    return node;
  }
  function taxTable(data) {
    const taxes = data.taxes, range = data.corporate_tax.range;
    const node = card('올해 세금 한눈에', won(taxes.due), '앞으로 낼 세금을 모두 더한 예상 금액입니다.');
    const table = element('table'), head = element('tr'), body = element('tbody'), top = element('thead');
    for (const title of ['세금', '올해 낸 돈', '앞으로 낼 돈']) { const cell = element('th', title); cell.scope = 'col'; head.append(cell); }
    top.append(head);
    const until = text => (text.slice(0, 4) === data.as_of.slice(0, 4) ? '' : text.slice(0, 4) + '년 ') + day(text);
    for (const row of taxes.rows) {
      const line = element('tr'), name = element('th', row.name.replace('법인지방', '법인 지방')), left = element('td');
      name.scope = 'row';
      for (const item of row.dues) {
        const back = item.due !== null && item.due < 0;
        left.append(element('span', won(back ? -item.due : item.due), 'amount'));
        if (back) left.append(element('small', '돌려받을 돈'));
        left.append(element('small', item.due === null ? (item.year ? item.year + '년 몫은 ' : '') + '아직 계산 못 함' : !item.due_on ? '적어 둔 예상 금액'
          : until(item.due_on) + (back ? '까지 신고' : item.due_on < data.as_of ? '까지였음' : '까지')));
      }
      if (!row.dues.length) left.append(element('span', '없음', 'muted'));
      line.append(name, element('td', won(row.paid), 'amount'), left);
      body.append(line);
    }
    const total = element('tr', undefined, 'total'), title = element('th', '합계');
    title.scope = 'row';
    total.append(title, element('td', won(taxes.paid), 'amount'), element('td', won(taxes.due), 'amount'));
    body.append(total);
    table.append(top, body);
    node.append(table);
    if (taxes.payments.length) {
      const list = element('ul');
      list.append(fold('올해 낸 내역', taxes.payments.length + '건', rows => { for (const paid of taxes.payments) rows.append(line(`${day(paid.date)} ${paid.name}`, won(paid.amount))); }));
      node.append(list);
    }
    if (range) node.append(element('p', `법인세와 법인지방소득세는 용도를 모르는 지출에 따라 합쳐서 ${won(range.low)}에서 ${won(range.high)} 사이입니다.`, 'muted'));
    if (taxes.rows.some(row => row.dues.some(item => item.due < 0))) node.append(element('p', '돌려받을 돈은 들어올 날을 몰라 합계와 예상 잔액에 넣지 않았습니다.', 'muted'));
    if (taxes.unanswered) node.append(element('p', `세금으로 보이지만 용도를 아직 답하지 않으신 출금 ${won(taxes.unanswered)}은 낸 돈에 넣지 않았습니다. 답해 주시면 낼 돈에서 빠집니다.`, 'muted'));
    if (taxes.refunded) node.append(element('p', `올해 돌려받은 세금 ${won(taxes.refunded)}은 낸 돈에서 빼지 않았습니다.`, 'muted'));
    if (taxes.insurance) node.append(element('p', `4대 보험으로 올해 낸 ${won(taxes.insurance)}은 세금이 아니어서 넣지 않았습니다.`, 'muted'));
    return node;
  }
  function askBox() {
    const node = element('section', undefined, 'card ask');
    node.append(element('h2', '궁금한 금액을 물어보세요'));
    const form = element('form'), input = element('input'), send = element('button', '물어보기', 'primary');
    input.id = 'money-question'; input.maxLength = 300; input.required = true; input.placeholder = '예: 이번 달에 나간 돈 얼마야?';
    input.setAttribute('aria-label', '궁금한 금액');
    send.type = 'submit';
    form.append(input, send);
    const reply = element('div');
    reply.setAttribute('aria-live', 'polite');
    let latest = 0;  // Answers may come back out of order; only the last question's is shown.
    const run = async (question, meant) => {
      const mine = ++latest;
      input.value = question;
      reply.replaceChildren(element('p', '장부를 찾고 있습니다.', 'muted'));
      try {
        const result = await post('/owner/ask', meant ? {question, meant} : {question});
        if (node !== asking || mine !== latest) return;
        reply.replaceChildren(element('p', result.text, 'answer'));
        if (result.options.length) {
          const choices = element('div', undefined, 'chips');
          for (const option of result.options) choices.append(button(option.label, () => run(question, option.intent)));
          reply.append(choices);
        }
        if (result.status === 'answered' && result.count) {
          const list = element('ul');
          list.append(fold('근거 거래', result.count + '건', rows => sources(rows, result)));
          reply.append(list);
        }
      } catch (error) { if (node === asking && mine === latest) reply.replaceChildren(element('p', error.message, 'error')); }
    };
    form.addEventListener('submit', event => { event.preventDefault(); run(input.value.trim()); });
    const chips = element('div', undefined, 'chips');
    for (const text of ['받을 돈 총 얼마야?', '지난달 나간 돈은?', '돈 모자라는 날 있어?', '올해 이익 얼마야?', '올해 세금 얼마 냈어?']) chips.append(button(text, () => run(text)));
    node.append(form, chips, reply);
    return node;
  }
  function render(root, data) {
    const month = data.points.find(p => p.days === 30);
    const now = element('div', undefined, 'now');
    const urgent = element('div', undefined, 'urgent');
    if (data.uncertain && data.balance !== null) urgent.append(element('p', '금액을 모르는 일정이 있어 모자라는 날을 다 알 수 없습니다. ' + data.uncertain, 'note'));
    if (data.shortfall) urgent.append(card(day(data.shortfall.date) + '에 돈이 모자랍니다', won(data.shortfall.amount), '알려 주신 일정과 세금만 넣어 계산했습니다.', 'alert'));
    const debts = data.unplanned;
    if (debts && data.balance !== null) urgent.append(card('지급일을 모르는 줄 돈이 있습니다', won(debts.amount),
      (debts.left_now < 0 ? `지금 통장으로 모두 내면 ${won(-debts.left_now)} 모자랍니다. ` : `지금 통장으로 모두 내면 ${won(debts.left_now)} 남습니다. `)
      + (debts.left_after === null ? '' : `알려진 일정대로 들어오고 나간 뒤 모두 내면 ${won(Math.abs(debts.left_after))} ${debts.left_after < 0 ? '모자랍니다' : '남습니다'}. `)
      + "모자라는 날 계산에는 빠져 있습니다. 아래 '줄 돈'에서 거래처를 눌러 지급일을 정해 주세요.", debts.left_now < 0 ? 'alert' : ''));
    const same = confirmCard(data);
    if (same) urgent.append(same);
    now.append(card('지금 통장', won(data.balance), data.reason || (data.balance_on ? '통장 기록은 ' + day(data.balance_on) + '까지 있습니다.' : '')));
    if (month) now.append(card('30일 뒤 예상', won(month.likely), month.reason ? month.reason : month.low === null ? '비교할 기록이 아직 적습니다.' : `보통 ${won(month.low)}에서 ${won(month.high)} 사이였습니다.`));
    if (data.known.length) {
      const plans = element('section', undefined, 'card'), list = element('ul');
      plans.append(element('h2', '알려진 일정'));
      for (const item of data.known) { const row = element('li'); row.append(line(item.due ? `${day(item.due)} 예정 ${item.party} · 아직 통장에 없음` : `${day(item.date)} ${item.party}`, won(item.amount)));
        if (item.maybe) row.append(element('p', `${day(item.maybe.date)} ${item.maybe.party} ${won(item.maybe.amount)}과 같은 건인가요? 그렇다면 알려 주세요. 지금은 따로 셉니다.`, 'muted'));
        list.append(row); }
      plans.append(list);
      const late = data.known.filter(item => item.due && item.amount > 0).reduce((sum, item) => sum + item.amount, 0);
      if (late) plans.append(element('p', `예정일이 지난 입금 ${won(late)}은 내일 들어오는 것으로 계산했습니다. 들어오지 않으면 그만큼 모자랄 수 있습니다.`, 'muted'));
      const unpaid = data.known.filter(item => item.due && item.amount < 0).reduce((sum, item) => sum - item.amount, 0);
      if (unpaid) plans.append(element('p', `예정일이 지난 나갈 돈 ${won(unpaid)}은 내일 나가는 것으로 계산했습니다.`, 'muted'));
      now.append(plans);
    }
    const balances = element('div', undefined, 'now');
    balances.append(owed('받을 돈', data.receivable), owed('줄 돈', data.payable));
    const year = element('div', undefined, 'now');
    const profit = profitCard('올해 이익 (지금까지)', data.year, '계산서를 끊지 않았지만 알려 주신 매출도 넣었습니다. '
      + (data.year.assumptions.length ? data.year.assumptions.join(' ') + ' ' : '')
      + (data.cards_until ? `카드 기록은 ${day(data.cards_until)}까지 있습니다.` : '카드 기록이 없어 실제보다 커 보일 수 있습니다.'));
    const tax = taxTable(data), past = closingCard(data), ask = [...(data.closing?.questions || []), ...data.year.questions];
    year.append(...(past ? [past] : []), tax, profit);
    if (ask.length) {
      const asks = element('section', undefined, 'card'), list = element('ul');
      asks.append(element('h2', '용도를 알려 주시면 더 정확해집니다'));
      for (const q of ask.slice(0, 8)) { const row = element('li'); row.append(line(day(q.date) + ' ' + q.party, won(q.amount))); list.append(row); }
      asks.append(list, button('답하러 가기', () => $('[data-view="questions"]').click(), 'primary'));
      year.append(asks);
    }
    asking ??= askBox();
    const typing = document.activeElement;
    root.replaceChildren(urgent, now, asking, balances, planCard(data), year, element('p', '계산서와 통장, 카드 기록으로 계산한 예상 금액입니다. 신고 금액은 세무사가 확정합니다.', 'small'));
    if (typing && asking.contains(typing)) typing.focus();
  }
  async function refreshMoney() {
    const root = $('#view-money'), version = ++generation, company = state.company;
    if (!company || root.hidden) return;
    if (!root.childElementCount) root.append(element('p', '금액을 계산하고 있습니다.'));
    try {
      const data = await request(prefix('/owner/money'));
      if (version === generation && company === state.company) render(root, data);
    } catch (error) {
      if (version === generation) root.replaceChildren(element('p', error.message, 'error'), button('다시 시도', refreshMoney));
    }
  }
  $('[data-view="money"]').addEventListener('click', refreshMoney);
  // Nothing of one session or company may outlive it, not even while the next one is loading.
  function forgetMoney() { generation++; asking = null; $('#view-money').replaceChildren(); }
  $('#owner-company').addEventListener('change', () => { forgetMoney(); refreshMoney(); });
  $('#owner-logout').addEventListener('click', forgetMoney);
  window.refreshMoney = refreshMoney;
  window.forgetMoney = forgetMoney;
})();
