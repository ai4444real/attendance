(() => {
    const container = document.getElementById('absences-courses');
    const notice = document.getElementById('absences-status');
    const visibility = document.getElementById('absences-visibility');
    const storageKey = 'attendance.absences.hidden-students';
    let courses = [];
    let hiddenStudents = new Set();
    try {
        const saved = JSON.parse(localStorage.getItem(storageKey) || '[]');
        if (Array.isArray(saved)) hiddenStudents = new Set(saved);
    } catch {
        // A missing or invalid saved preference starts with all rows visible.
    }
    const labels = {
        presente: 'Presente',
        prima_meta: 'Prima metà',
        seconda_meta: 'Seconda metà',
        assente: 'Assente',
    };

    function element(tag, value = '') {
        const node = document.createElement(tag);
        node.textContent = value;
        return node;
    }

    function studentKey(course, student) {
        return JSON.stringify([course.name, student.name.trim().toLocaleLowerCase('it').replace(/\s+/g, ' ')]);
    }

    function render() {
        const sections = [];
        for (const course of courses) {
            const students = course.students.filter(student => {
                const hidden = hiddenStudents.has(studentKey(course, student));
                return visibility.value === 'all' || hidden === (visibility.value === 'hidden');
            });
            if (students.length) sections.push(renderCourse(course, students));
        }
        container.replaceChildren(...sections);
        notice.textContent = sections.length ? '' : 'Nessuno studente in questa vista.';
        notice.hidden = sections.length > 0;
    }

    function renderCourse(course, students) {
        const section = element('section');
        section.className = 'course';
        section.append(element('h2', course.name));
        const scroll = element('div');
        scroll.className = 'scroll';
        const table = element('table');
        table.setAttribute('aria-label', course.name);
        const header = table.createTHead().insertRow();
        const studentHeader = element('th', 'Studente');
        studentHeader.scope = 'col';
        header.append(studentHeader);
        for (const lesson of course.lessons) {
            const cell = element('th');
            cell.scope = 'col';
            cell.title = [lesson.date, lesson.topic].filter(Boolean).join(' · ');
            cell.append(element('span', lesson.date.slice(5).split('-').reverse().join('/')));
            header.append(cell);
        }

        const body = table.createTBody();
        students.sort((a, b) => a.name.localeCompare(b.name, 'it'));
        for (const student of students) {
            const row = body.insertRow();
            const name = element('th');
            name.scope = 'row';
            const heading = element('div');
            heading.className = 'student-heading';
            const label = element('span', student.name);
            const key = studentKey(course, student);
            const hidden = hiddenStudents.has(key);
            const action = element('button', hidden ? 'Ripristina' : '×');
            action.type = 'button';
            action.className = 'visibility-button';
            action.title = (hidden ? 'Ripristina ' : 'Nascondi ') + student.name + ' in ' + course.name;
            action.setAttribute('aria-label', action.title);
            action.addEventListener('click', () => {
                const updated = new Set(hiddenStudents);
                if (hidden) updated.delete(key);
                else updated.add(key);
                try {
                    localStorage.setItem(storageKey, JSON.stringify([...updated]));
                } catch {
                    notice.textContent = 'Impossibile salvare la visibilità in questo browser.';
                    notice.hidden = false;
                    return;
                }
                hiddenStudents = updated;
                render();
                visibility.focus({preventScroll: true});
            });
            heading.append(label, action);
            name.append(heading);
            row.append(name);
            let streak = 0;
            for (const lesson of course.lessons) {
                const status = student.statuses[lesson.id];
                const absent = !status || status === 'assente';
                streak = absent ? streak + 1 : 0;
                const link = element('a');
                link.className = 'lesson-link';
                link.href = '/attendance/drafts?lesson_id=' + encodeURIComponent(lesson.id);
                link.target = '_blank';
                link.rel = 'noopener';
                link.title = [student.name, lesson.date, lesson.topic, labels[status] || 'Nessuna presenza registrata']
                    .filter(Boolean).join(' · ');
                link.setAttribute('aria-label', link.title);
                const dot = element('span');
                dot.className = 'dot ' + (absent ? 'assente' : status);
                dot.setAttribute('aria-hidden', 'true');
                link.append(dot);
                row.insertCell().append(link);
            }
            if (streak >= 3) {
                const followup = element('span', 'Da chiamare · ' + streak + ' assenze');
                followup.className = 'callout';
                name.append(followup);
            }
        }
        scroll.append(table);
        section.append(scroll);
        return section;
    }

    async function load() {
        try {
            const response = await fetch('/api/attendance/absences', {cache: 'no-store'});
            if (!response.ok) throw new Error('Impossibile caricare le presenze ufficiali.');
            ({courses} = await response.json());
            visibility.value = 'visible';
            visibility.disabled = false;
            render();
        } catch {
            notice.textContent = 'Impossibile caricare le presenze ufficiali. Ricarica la pagina per riprovare.';
        }
    }

    visibility.addEventListener('change', render);
    load();
})();
