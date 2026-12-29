(function () {
    "use strict";

    // WhatsApp se abre en otra pestaña: al volver, la lista se recarga con el aviso ya anotado.
    document.querySelectorAll("[data-abrir-whatsapp]").forEach(function (form) {
        form.addEventListener("submit", function () {
            document.addEventListener("visibilitychange", function () {
                if (document.visibilityState === "visible") {
                    window.location.reload();
                }
            });
        });
    });
})();
