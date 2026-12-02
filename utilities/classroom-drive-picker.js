(() => {
    "use strict";

    const container = document.querySelector("#classroom-drive-picker");
    if (!container) return;

    const open = container.querySelector("[data-open]");
    const remove = container.querySelector("[data-remove]");
    const status = container.querySelector("[data-status]");
    const selected = container.querySelector("[data-selected]");
    const fileId = container.querySelector("[name=drive_file_id]");
    const fileName = container.querySelector("[name=drive_file_name]");
    const scope = "https://www.googleapis.com/auth/drive.file";
    let driveToken;
    let expiresAt = 0;
    let chooseAccount = false;

    function updateSelection(id, name) {
        fileId.value = id;
        fileName.value = name;
        selected.textContent = id ? "Allegato selezionato: " + (name || id) : "Nessun allegato selezionato.";
        remove.hidden = !id;
    }

    function initialize() {
        const picker = window.google.picker;
        const oauth = window.google.accounts.oauth2;

        function showPicker() {
            const view = () => new picker.DocsView(picker.ViewId.DOCS)
                .setIncludeFolders(true)
                .setSelectFolderEnabled(false)
                .setMode(picker.DocsViewMode.LIST);
            new picker.PickerBuilder()
                .addView(view())
                .addView(view().setEnableDrives(true))
                .setOAuthToken(driveToken)
                .setDeveloperKey(container.dataset.apiKey)
                .setAppId(container.dataset.projectNumber)
                .setOrigin(window.location.origin)
                .setLocale("it")
                .setCallback(result => {
                    const action = result[picker.Response.ACTION];
                    if (action === picker.Action.PICKED) {
                        const file = result[picker.Response.DOCUMENTS][0];
                        updateSelection(file[picker.Document.ID], file[picker.Document.NAME]);
                        container.dispatchEvent(new CustomEvent("drive-file-picked", {
                            detail: {drive_id: fileId.value, name: fileName.value},
                        }));
                    }
                    if (action === picker.Action.PICKED || action === picker.Action.CANCEL) open.focus();
                })
                .build()
                .setVisible(true);
        }

        function openPickerIfReady() {
            try {
                showPicker();
            } catch {
                status.textContent = "Impossibile aprire Google Picker.";
            }
        }

        const client = oauth.initTokenClient({
            client_id: container.dataset.clientId,
            scope,
            include_granted_scopes: false,
            ...(container.dataset.loginHint ? {login_hint: container.dataset.loginHint, prompt: ""} : {}),
            callback: response => {
                open.disabled = false;
                if (response.error || !response.access_token || !oauth.hasGrantedAllScopes(response, scope)) {
                    chooseAccount = Boolean(container.dataset.loginHint);
                    status.textContent = "Google Drive non autorizzato. Riprova con l’account che può aprire il file.";
                    return;
                }
                driveToken = response.access_token;
                expiresAt = Date.now() + Number(response.expires_in || 0) * 1000;
                status.textContent = "";
                openPickerIfReady();
            },
            error_callback: error => {
                open.disabled = false;
                status.textContent = error.type === "popup_closed"
                    ? "Autorizzazione Google annullata."
                    : "Non è stato possibile aprire la finestra di autorizzazione Google.";
            },
        });
        open.addEventListener("click", () => {
            status.textContent = "";
            if (driveToken && Date.now() + 30000 < expiresAt) {
                openPickerIfReady();
                return;
            }
            open.disabled = true;
            try {
                client.requestAccessToken(chooseAccount ? {prompt: "select_account", login_hint: ""} : {});
            } catch {
                open.disabled = false;
                status.textContent = "Impossibile avviare l’autorizzazione Google Drive.";
            }
        });
        open.disabled = false;
    }

    remove.addEventListener("click", () => {
        updateSelection("", "");
        open.focus();
    });
    updateSelection(fileId.value, fileName.value);
    function unavailable() {
        status.textContent = "Impossibile caricare Google Picker. Ricarica la pagina e riprova.";
    }
    if (!container.dataset.apiKey || !container.dataset.clientId || !container.dataset.projectNumber) {
        status.textContent = "Google Picker richiede la configurazione della chiave API sul server.";
        return;
    }
    if (!window.gapi || !window.google?.accounts?.oauth2) {
        unavailable();
        return;
    }
    window.gapi.load("picker", {
        callback: initialize,
        onerror: unavailable,
        timeout: 10000,
        ontimeout: unavailable,
    });
})();
