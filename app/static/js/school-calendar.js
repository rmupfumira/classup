// School calendar: admins add, change and remove school dates
// (POST/PUT/DELETE /api/v1/school-calendar/items).
(() => {
    const URL = '/api/v1/school-calendar/items';
    const dialog = () => document.getElementById('cal-item-dialog');

    window.calItemKind = (select) => {
        // A school-closed date closes the school; others don't by default.
        const form = select.form;
        if (!form.elements.id.value) form.elements.closes_school.checked = select.value === 'HOLIDAY';
    };

    window.calItemOpen = (button) => {
        const d = dialog();
        const form = d.querySelector('form');
        form.reset();
        const item = button ? JSON.parse(button.dataset.item) : null;
        form.elements.id.value = item ? item.id : '';
        form.elements.kind.value = item ? item.kind : 'HOLIDAY';
        form.elements.title.value = item ? item.title : '';
        form.elements.description.value = item ? item.description : '';
        form.elements.start_date.value = item ? item.start_date : '';
        form.elements.end_date.value = item ? item.end_date : '';
        form.elements.closes_school.checked = item ? item.closes_school : true;
        form.elements.visible_to_parents.checked = item ? item.visible_to_parents : true;
        d.querySelector('h3').textContent = item ? 'Change date' : 'Add a date';
        d.showModal();
    };

    window.calItemSave = async (event) => {
        event.preventDefault();
        const form = event.target;
        const f = form.elements;
        const body = {
            kind: f.kind.value,
            title: f.title.value.trim(),
            description: f.description.value.trim() || null,
            start_date: f.start_date.value,
            end_date: f.end_date.value || f.start_date.value,
            closes_school: f.closes_school.checked,
            visible_to_parents: f.visible_to_parents.checked,
        };
        const id = f.id.value;
        const button = form.querySelector('button[type=submit]');
        button.disabled = true;
        try {
            const res = await ClassUp.fetch(id ? `${URL}/${id}` : URL, { method: id ? 'PUT' : 'POST', body });
            ClassUp.toast(res.message || 'Saved.', 'success');
            window.location.reload();
        } catch (_) {
            button.disabled = false;   // ClassUp.fetch already showed the error
        }
    };

    window.calItemRemove = async (id) => {
        const ok = await ClassUp.confirm('Remove this date from the school calendar?',
                                         { confirmText: 'Remove', danger: true });
        if (!ok) return;
        try {
            await ClassUp.fetch(`${URL}/${id}`, { method: 'DELETE' });
            window.location.reload();
        } catch (_) { /* toast already shown */ }
    };
})();
