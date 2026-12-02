(() => {
    "use strict";

    const $ = id => document.getElementById(id);
    const app = $("lessons-app");
    const endpoint = "/utilities/internal-tools/lessons";
    const form = $("lesson-form");
    const picker = $("classroom-drive-picker");
    const field = name => form.elements.namedItem(name);
    const actions = [...form.querySelectorAll("[data-sync]")];
    const savedFields = ["title", "topic", "description", "lesson_date", "start_time", "end_time", "teacher_id", "tutor_id"];
    let data;
    let lessonId;
    let attachments = [];
    let busy = false;

    function element(tag, value) {
        const node = document.createElement(tag);
        node.textContent = value;
        return node;
    }

    function notify(message = "", error = false) {
        const notice = $("lessons-notice");
        notice.textContent = message;
        notice.classList.toggle("lessons-error", error);
    }

    function reconnectIfNeeded(status) {
        if (status !== 401 || !data?.google_connected) return;
        data.google_connected = false;
        $("lesson-google").textContent = "Ricollega Google";
        $("lesson-google").hidden = false;
    }

    async function api(path, method = "GET", body) {
        const response = await fetch(endpoint + path, {
            method,
            headers: {"Accept": "application/json", "Content-Type": "application/json", "X-Lessons-CSRF": app.dataset.token},
            body: body === undefined ? undefined : JSON.stringify(body),
            cache: "no-store",
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            reconnectIfNeeded(response.status);
            const detail = Array.isArray(result.detail) ? result.detail.map(item => item.msg).join(" · ") : result.detail;
            throw new Error(detail || "Impossibile completare l’operazione (HTTP " + response.status + ").");
        }
        return result;
    }

    function showProgress(message = "", error = false) {
        const node = $("lesson-progress");
        node.textContent = message;
        node.hidden = !message;
        node.classList.toggle("lessons-error", error);
    }

    async function syncWithProgress(operation) {
        const response = await fetch(endpoint + "/items/" + lessonId + "/sync/" + operation + "?stream=true", {
            method: "POST",
            headers: {"Accept": "application/x-ndjson", "X-Lessons-CSRF": app.dataset.token},
            cache: "no-store",
        });
        if (!response.ok) {
            reconnectIfNeeded(response.status);
            const error = await response.json().catch(() => ({}));
            throw new Error(error.detail || "Impossibile avviare la sincronizzazione.");
        }
        if (!response.body) throw new Error("Aggiornamenti non disponibili. Verifica l’esito prima di riprovare.");
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let confirmed = 0;
        let failed = 0;
        let completed = false;

        function update(message) {
            if (message.type === "connecting") {
                showProgress("Connessione a Google…");
            } else if (message.type === "working") {
                const action = operation === "calendar" ? "Aggiorno il calendario" : "Pubblico il materiale";
                showProgress(action + " per " + message.course + " (" + message.index + " di " + message.total + ")…");
            } else if (message.type === "result") {
                const item = message.result;
                const row = element("li", item.course + " · " + (item.error || "Fatto"));
                row.classList.toggle("lessons-error", Boolean(item.error));
                $("lesson-results").append(row);
                if (item.error) failed++;
                else confirmed++;
            } else if (message.type === "done") {
                completed = true;
            } else if (message.type === "error") {
                reconnectIfNeeded(message.status);
                throw new Error(message.message);
            }
        }

        try {
            while (true) {
                const {value, done} = await reader.read();
                buffer += decoder.decode(value, {stream: !done});
                const lines = buffer.split("\n");
                buffer = lines.pop();
                for (const line of lines) {
                    if (line.trim()) update(JSON.parse(line));
                }
                if (done) break;
            }
        } finally {
            reader.releaseLock();
        }
        if (!completed) throw new Error("Aggiornamento interrotto. Sono visibili solo gli esiti già ricevuti.");
        const total = confirmed + failed;
        showProgress(failed ? "Completati " + confirmed + " di " + total + " corsi. Controlla gli esiti." :
            "Fatto. " + (total === 1 ? "Un corso confermato." : total + " corsi confermati."), Boolean(failed));
    }

    function view(name) {
        $("lesson-list").hidden = name !== "lessons";
        $("lesson-editor").hidden = name !== "editor";
        $("course-list").hidden = name !== "courses";
        app.querySelectorAll("[data-view]").forEach(button => {
            button.setAttribute("aria-pressed", String(button.dataset.view === (name === "editor" ? "lessons" : name)));
        });
    }

    function syncButtons() {
        actions.forEach(button => {
            button.disabled = busy || !lessonId || !data?.google_connected;
        });
    }

    function renderLists() {
        $("lesson-google").hidden = data.google_connected;
        const rows = data.lessons.map(lesson => {
            const row = document.createElement("tr");
            const title = document.createElement("td");
            const button = element("button", lesson.title);
            button.type = "button";
            button.addEventListener("click", () => run(async () => openLesson(await api("/items/" + lesson.id))));
            title.append(button);
            const date = lesson.lesson_date.split("-").reverse().join(".");
            row.append(title, element("td", date + " · " + lesson.start_time.slice(0, 5) + "–" + lesson.end_time.slice(0, 5)),
                element("td", [lesson.teacher, lesson.tutor].filter(Boolean).join(" · ") || "—"),
                element("td", (lesson.targets || []).join(", ")));
            return row;
        });
        $("lesson-rows").replaceChildren(...rows);
        $("lessons-empty").textContent = "Nessuna lezione. Crea la prima con Nuova lezione.";
        $("lessons-empty").hidden = Boolean(rows.length);
        $("lessons-table").hidden = !rows.length;
        const courseRows = data.courses.map(course => {
            const row = document.createElement("tr");
            row.append(...[course.name, course.key, course.description, course.classroom_id, course.calendar_id]
                .map(value => element("td", value || "—")));
            return row;
        });
        $("course-rows").replaceChildren(...courseRows);
    }

    async function refresh() {
        data = await api("/data");
        renderLists();
        syncButtons();
    }

    function renderAttachments() {
        $("lesson-attachments").replaceChildren(...attachments.map(file => {
            const row = element("li", file.name || file.drive_id);
            const remove = element("button", "Rimuovi");
            remove.type = "button";
            remove.addEventListener("click", () => {
                attachments = attachments.filter(item => item.drive_id !== file.drive_id);
                renderAttachments();
            });
            row.append(remove);
            return row;
        }));
    }

    function toggleHomeTarget() {
        $("lesson-targets").querySelectorAll("input").forEach(input => {
            input.disabled = input.value === field("home_course").value;
        });
    }

    function openLesson(lesson = {}) {
        lessonId = lesson.id;
        view("editor");
        form.reset();
        $("lesson-heading").textContent = lessonId ? lesson.title : "Nuova lezione";
        showProgress();
        $("lesson-results").replaceChildren();
        for (const role of ["teacher_id", "tutor_id"]) {
            field(role).replaceChildren(new Option("Scegli", ""), ...data.instructors.map(person => new Option(person.name, person.id)));
        }
        for (const name of savedFields) {
            const value = lesson[name] ?? "";
            field(name).value = name.endsWith("_time") ? value.slice(0, 5) : value;
        }
        const courses = data.courses.filter(course => course.calendar_id && course.classroom_id);
        const targets = (lesson.targets || []).map(target => target.course_id);
        field("home_course").replaceChildren(new Option("Scegli il corso", ""), ...courses.map(course => new Option(course.label, course.id)));
        field("home_course").value = targets[0] || "";
        $("lesson-targets").replaceChildren(...courses.map(course => {
            const label = document.createElement("label");
            const input = document.createElement("input");
            input.type = "checkbox";
            input.value = course.id;
            input.checked = targets.slice(1).includes(course.id);
            label.append(input, document.createTextNode(course.label));
            return label;
        }));
        toggleHomeTarget();
        attachments = (lesson.attachments || []).slice();
        renderAttachments();
        syncButtons();
        field("title").focus();
    }

    function lessonValues() {
        const values = Object.fromEntries(savedFields.map(name => [name, field(name).value]));
        for (const role of ["teacher_id", "tutor_id"]) values[role] = Number(values[role]) || null;
        values.targets = [Number(field("home_course").value), ...[...$("lesson-targets").querySelectorAll("input:checked:not(:disabled)")]
            .map(input => Number(input.value))];
        values.attachments = attachments;
        return values;
    }

    async function save() {
        const values = lessonValues();
        const result = await api(lessonId ? "/items/" + lessonId : "/items", lessonId ? "PUT" : "POST", values);
        lessonId = result.id;
        $("lesson-heading").textContent = values.title;
    }

    async function run(operation) {
        if (busy) return;
        busy = true;
        syncButtons();
        notify();
        try {
            await operation();
        } catch (error) {
            notify(error.message, true);
        } finally {
            busy = false;
            syncButtons();
        }
    }

    app.querySelectorAll("[data-view]").forEach(button => button.addEventListener("click", () => view(button.dataset.view)));
    $("new-lesson").addEventListener("click", () => {
        if (data && !busy) openLesson();
    });
    $("close-lesson").addEventListener("click", () => view("lessons"));
    field("home_course").addEventListener("change", toggleHomeTarget);
    picker.addEventListener("drive-file-picked", event => {
        const file = event.detail;
        if (!attachments.some(item => item.drive_id === file.drive_id)) attachments.push(file);
        renderAttachments();
        picker.querySelector("[data-remove]").click();
    });
    form.addEventListener("submit", event => {
        event.preventDefault();
        run(async () => {
            await save();
            notify("Lezione salvata.");
            await refresh();
        });
    });
    actions.forEach(button => button.addEventListener("click", () => {
        if (!form.reportValidity()) return;
        run(async () => {
            $("lesson-results").replaceChildren();
            showProgress("Salvataggio della lezione…");
            try {
                await save();
                showProgress("Connessione a Google…");
                await syncWithProgress(button.dataset.sync);
            } catch (error) {
                showProgress(error.message, true);
                return;
            }
            await refresh();
        });
    }));
    $("course-form").addEventListener("submit", event => {
        event.preventDefault();
        const course = Object.fromEntries(new FormData(event.currentTarget));
        run(async () => {
            await api("/courses", "POST", course);
            $("course-form").reset();
            notify("Corso salvato.");
            await refresh();
        });
    });
    run(refresh);
})();
