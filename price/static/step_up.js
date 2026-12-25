'use strict';

async function sessionFetch(url, options) {
  const response = await fetch(url, options);
  if (response.status !== 403 || (await response.clone().json()).code !== 'STEP_UP_REQUIRED') return response;

  const dialog = document.createElement('dialog');
  dialog.innerHTML = `<form method="dialog">
    <label>계속하려면 비밀번호를 입력해 주세요.
      <input type="password" autocomplete="current-password" required autofocus>
    </label>
    <p>확인 후 10분 동안 다시 묻지 않습니다.</p>
    <p role="alert"></p>
    <button type="submit">확인</button>
    <button type="button">취소</button>
  </form>`;
  const input = dialog.querySelector('input');
  const submit = dialog.querySelector('[type=submit]');
  dialog.querySelector('[type=button]').onclick = () => dialog.close();
  dialog.querySelector('form').onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    try {
      const body = JSON.stringify({password: input.value});
      input.value = '';
      const check = await fetch('/api/session/step-up', {
        method: 'POST', credentials: 'same-origin', body,
        headers: {'content-type': 'application/json', 'x-csrf-token': new Headers(options.headers).get('x-csrf-token')}
      });
      const result = await check.json();
      if (check.ok && result.verified) dialog.close('verified');
      else dialog.querySelector('[role=alert]').textContent = result.message;
    } catch {
      dialog.querySelector('[role=alert]').textContent = '서버 연결을 확인해 주세요.';
    } finally {
      submit.disabled = false;
      input.focus();
    }
  };
  document.body.append(dialog);
  await new Promise(resolve => {
    dialog.onclose = resolve;
    dialog.showModal();
  });
  dialog.remove();
  if (dialog.returnValue !== 'verified') throw new Error('작업을 취소했습니다.');
  return fetch(url, options);
}
