'use strict';
(() => {
  let generation = 0;
  function clear() {
    generation++;
    $('#monthly-close')?.remove();
  }
  async function refresh() {
    clear();
    const month = $('#book-month')?.value;
    if (!month || !state.company || $('#view-results').hidden) return;
    const company = state.company, version = generation;
    const panel = element('section', undefined, 'panel');
    panel.id = 'monthly-close';
    panel.setAttribute('aria-live', 'polite');
    panel.append(element('p', '마감에 필요한 자료를 확인하고 있습니다.'));
    $('#book-period-controls').after(panel);
    const query = '?month=' + encodeURIComponent(month);
    try {
      const result = await request(prefix('/owner/monthly-close' + query));
      if (version !== generation || company !== state.company) return;
      const status = result.finished ? '마감 완료' : '확인 ' + result.groups.length + '가지';
      panel.replaceChildren(element('h2', month + ' 마감 점검 · ' + status),
        element('p', `장부 반영 ${result.recorded}/${result.total}건 · 수집 확인 ${result.confirmed}/${result.required}종`));
      if (result.groups.length) {
        panel.append(element('p', '한 거래에 여러 사유가 있을 수 있어 금액을 합산하지 않습니다.', 'note'));
      }
      for (const group of result.groups) {
        const row = element('div', undefined, 'document');
        const detail = element('div');
        const amount = group.amount === null ? '' : ' · ' + (group.currency === 'KRW'
          ? money(group.amount) : group.amount.toLocaleString('ko-KR') + ' ' + group.currency);
        detail.append(element('strong', group.label + ' · ' + group.count + '건' + amount), element('p', group.step));
        row.append(detail, element('span', group.who, 'pill attention'));
        panel.append(row);
      }
      if (state.home?.company.role !== 'viewer') {
        const link = element('a', '세무사 전달 자료 받기 (ZIP)');
        link.href = prefix('/owner/handover.zip' + query);
        link.download = 'price-' + month + '.zip';
        panel.append(element('p', '검토용 자료이며 세금 신고서가 아닙니다.'), link);
      }
    } catch (error) {
      if (version === generation) panel.replaceChildren(element('p', error.message, 'error'));
    }
  }
  $('[data-view="results"]').addEventListener('click', refresh);
  $('#owner-company').addEventListener('change', refresh);
  $('#owner-logout').addEventListener('click', clear);
  $('#view-results').addEventListener('click', e => {
    if (e.target.closest('#book-period-form button')) refresh();
  });
  $('#view-results').addEventListener('submit', refresh);
  $('#view-results').addEventListener('change', e => {
    if (e.target.id === 'book-month') {
      renderBookResults().catch(showError);
      refresh();
    }
  });
})();
