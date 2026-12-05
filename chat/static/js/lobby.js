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
    const search = document.getElementById('roomSearchInput');
    const filters = document.getElementById('roomFilterPills');
    const rooms = Array.from(document.querySelectorAll('.room-item'));
    const empty = document.getElementById('noRoomsMatch');
    const count = document.getElementById('visibleRoomsCount');
    let activeFilter = 'all';
    function applyFilter() {
        if (!rooms.length) return;
        const query = search.value.trim().toLocaleLowerCase('ro');
        let shown = 0;
        rooms.forEach(function (room) {
            const privateRoom = room.dataset.private === 'true';
            const matchesFilter = activeFilter === 'all' ||
                (activeFilter === 'public' && !privateRoom) ||
                (activeFilter === 'private' && privateRoom) ||
                (activeFilter === 'mine' && room.dataset.mine === 'true');
            const matchesQuery = (room.dataset.name + ' ' + room.dataset.desc).includes(query);
            room.classList.toggle('d-none', !matchesFilter || !matchesQuery);
            if (matchesFilter && matchesQuery) shown++;
        });
        empty.classList.toggle('d-none', shown > 0);
        count.textContent = shown + (shown === 1 ? ' cameră' : ' camere');
    }
    if (search) search.addEventListener('input', applyFilter);
    if (filters) filters.addEventListener('click', function (event) {
        const button = event.target.closest('button[data-filter]');
        if (!button) return;
        activeFilter = button.dataset.filter;
        filters.querySelectorAll('button').forEach(function (item) {
            item.setAttribute('aria-pressed', String(item === button));
        });
        applyFilter();
    });
})();
