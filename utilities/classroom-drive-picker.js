(() => {
    "use strict";

    const picker = document.querySelector("#classroom-drive-picker");
    if (!picker) return;

    const details = picker.querySelector("details");
    const status = picker.querySelector("[data-status]");
    const files = picker.querySelector("[data-files]");
    const folderName = picker.querySelector("[data-folder]");
    const up = picker.querySelector("[data-up]");
    const more = picker.querySelector("[data-more]");
    const remove = picker.querySelector("[data-remove]");
    const selected = picker.querySelector("[data-selected]");
    const fileId = picker.querySelector("[name=drive_file_id]");
    const fileName = picker.querySelector("[name=drive_file_name]");
    const folderType = "application/vnd.google-apps.folder";
    let path = [{id: "root", name: "Il mio Drive"}];
    let nextPage = "";
    let pending;

    function updateSelection(id, name) {
        fileId.value = id;
        fileName.value = name;
        selected.textContent = id ? `Allegato selezionato: ${name || id}` : "Nessun allegato selezionato.";
        remove.hidden = !id;
    }

    function addFile(file) {
        const id = file.shortcutDetails?.targetId || file.id;
        const isFolder = (file.shortcutDetails?.targetMimeType || file.mimeType) === folderType;
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = isFolder ? `Apri cartella: ${file.name}` : file.name;
        button.addEventListener("click", () => {
            if (isFolder) {
                path.push({id, name: file.name});
                loadFiles();
            } else {
                updateSelection(id, file.name);
                details.open = false;
                remove.focus();
            }
        });
        item.append(button);
        files.append(item);
    }

    async function loadFiles(page = "") {
        pending?.abort();
        const request = new AbortController();
        pending = request;
        const folder = path[path.length - 1];
        folderName.textContent = path.map(entry => entry.name).join(" / ");
        up.hidden = path.length < 2;
        more.hidden = true;
        if (!page) files.replaceChildren();
        status.textContent = "Caricamento…";
        const query = new URLSearchParams({folder: folder.id, page_token: page});
        try {
            const response = await fetch(`${picker.dataset.url}?${query}`, {
                signal: request.signal,
                headers: {Accept: "application/json"},
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || "Impossibile leggere Google Drive.");
            if (request.signal.aborted) return;
            (data.files || []).forEach(addFile);
            nextPage = data.nextPageToken || "";
            more.hidden = !nextPage;
            status.textContent = files.children.length || nextPage ? "" : "Nessun file in questa posizione.";
        } catch (error) {
            if (request.signal.aborted) return;
            status.textContent = error.message;
            more.hidden = !page;
        }
    }

    details.addEventListener("toggle", () => {
        if (details.open && !pending) loadFiles();
    });
    picker.querySelectorAll("[data-root]").forEach(button => {
        button.addEventListener("click", () => {
            path = [{id: button.dataset.root, name: button.textContent}];
            loadFiles();
        });
    });
    up.addEventListener("click", () => {
        path.pop();
        loadFiles();
    });
    more.addEventListener("click", () => loadFiles(nextPage));
    remove.addEventListener("click", () => {
        updateSelection("", "");
        details.querySelector("summary").focus();
    });
    updateSelection(fileId.value, fileName.value);
})();
