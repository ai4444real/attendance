(() => {
    const container = document.getElementById('absences-courses');
    const notice = document.getElementById('absences-status');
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

    function renderCourse(course) {
        const section = element('section');
        section.className = 'course';
        section.append(element('h2', course.name));
        if (!course.students.length) {
            section.append(element('p', 'Nessuno studente con almeno una presenza.'));
            return section;
        }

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
        const students = [...course.students].sort((a, b) => a.name.localeCompare(b.name, 'it'));
        for (const student of students) {
            const row = body.insertRow();
            const name = element('th', student.name);
            name.scope = 'row';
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
            const {courses} = await response.json();
            container.replaceChildren(...courses.map(renderCourse));
            notice.textContent = courses.length ? '' : 'Nessun corso con lezioni ufficiali.';
            notice.hidden = Boolean(courses.length);
        } catch {
            notice.textContent = 'Impossibile caricare le presenze ufficiali. Ricarica la pagina per riprovare.';
        }
    }

    load();
})();
