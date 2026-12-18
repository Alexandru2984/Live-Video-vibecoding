(function () {
    'use strict';
    const form = document.getElementById('createRoomForm');
    if (form) {
        const feedback = document.getElementById('message');
        const submit = form.querySelector('button[type="submit"]');
        form.addEventListener('submit', async function (event) {
            event.preventDefault();
            if (submit.disabled) return;
            submit.disabled = true;
            submit.textContent = 'Se creează…';
            feedback.replaceChildren();
            try {
                const response = await fetch(form.action, {
                    method: 'POST', body: new FormData(form),
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                });
                const data = await response.json();
                if (response.ok && data.success) {
                    window.location.assign('/room/' + encodeURIComponent(data.room_name) + '/');
                    return;
                }
                const alert = document.createElement('p');
                alert.className = 'text-danger mb-0';
                alert.textContent = data.error || 'Camera nu a putut fi creată. Încearcă din nou.';
                feedback.replaceChildren(alert);
            } catch (_) {
                feedback.textContent = 'Conexiunea s-a întrerupt. Verifică dacă a apărut camera înainte de a reîncerca.';
            }
            submit.disabled = false;
            submit.textContent = 'Creează camera';
        });
    }
    const direct = document.getElementById('directMessageForm');
    if (direct) {
        const feedback = document.getElementById('directFeedback');
        const button = direct.querySelector('button');
        direct.addEventListener('submit', async function (event) {
            event.preventDefault();
            button.disabled = true;
            feedback.textContent = 'Se deschide…';
            try {
                const response = await fetch(direct.action, {
                    method: 'POST', body: new FormData(direct),
                    headers: {'X-Requested-With': 'XMLHttpRequest'},
                });
                const data = await response.json();
                if (response.ok && data.success) { window.location.assign(data.url); return; }
                feedback.textContent = data.error || 'Conversația nu este disponibilă.';
            } catch (_) {
                feedback.textContent = 'Conversația nu este disponibilă. Verifică numele și conexiunea.';
            } finally { button.disabled = false; }
        });
    }
})();
