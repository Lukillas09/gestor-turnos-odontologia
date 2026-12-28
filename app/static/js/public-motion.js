(function () {
    "use strict";

    const topbar = document.querySelector(".public-topbar");

    // La barra se va al bajar y vuelve al subir, sin esconder un menú abierto ni el foco del teclado.
    if (topbar) {
        const menu = topbar.querySelector(".public-mobile-menu");
        let ultimo = window.scrollY;
        let pendiente = false;

        function actualizar() {
            pendiente = false;
            // Acotado: el rebote de iOS en los extremos no cuenta como cambio de dirección.
            const maximo = document.documentElement.scrollHeight - window.innerHeight;
            const actual = Math.max(0, Math.min(window.scrollY, maximo));

            if (Math.abs(actual - ultimo) < 8) {
                return;
            }

            const ocultar =
                actual > ultimo &&
                actual > topbar.offsetHeight &&
                !(menu && menu.open) &&
                !topbar.querySelector(":focus-visible");
            topbar.classList.toggle("is-hidden", ocultar);
            ultimo = actual;
        }

        window.addEventListener(
            "scroll",
            function () {
                if (!pendiente) {
                    pendiente = true;
                    window.requestAnimationFrame(actualizar);
                }
            },
            { passive: true }
        );
        topbar.addEventListener("focusin", function () {
            topbar.classList.remove("is-hidden");
        });
    }

    // Portada: el botón fijo sobra, y puede tapar al principal, mientras ese está a la vista.
    const botonFijo = document.querySelector(".public-home-sticky-cta");
    const botonPrincipal = document.querySelector(".public-home-hero .public-primary-button");

    if (botonFijo && botonPrincipal && "IntersectionObserver" in window) {
        new IntersectionObserver(function (entradas) {
            botonFijo.hidden = entradas[entradas.length - 1].isIntersecting;
        }).observe(botonPrincipal);
    }

    // Portada: lo que está más abajo aparece al llegar. Sin este script, todo queda visible.
    if (
        !document.querySelector(".public-home-hero") ||
        !("IntersectionObserver" in window) ||
        window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ) {
        return;
    }

    const estilos = getComputedStyle(document.documentElement);
    const DURACION = parseFloat(estilos.getPropertyValue("--motion-reveal")) || 1100;
    const CURVA = estilos.getPropertyValue("--ease-reveal").trim() || "ease";
    const SUBIR = "translateY(36px)";
    const SUBIR_MAS = "translateY(56px)";
    const CRECER = "scale(0.94)";
    const grupos = new Map();

    function preparar(selector, desde, hijos) {
        document.querySelectorAll(selector).forEach(function (bloque) {
            if (bloque.getBoundingClientRect().top < window.innerHeight) {
                return;
            }
            const elementos = hijos ? Array.from(bloque.children) : [bloque];
            elementos.forEach(function (elemento) {
                elemento.classList.add("is-waiting");
            });
            grupos.set(bloque, { elementos: elementos, desde: desde });
        });
    }

    preparar(".public-home-photo-wide, .public-home-final-card", CRECER);
    // Sin escala: achicaría el mapa y su texto temblaría.
    preparar(".public-home-place", SUBIR_MAS);
    preparar(
        ".public-home-section > h2, .public-home-heading, .public-home-how > h2, .public-home-info h2, .public-home-whatsapp",
        SUBIR
    );
    preparar(".public-home-reasons li, .public-home-steps > li, .public-home-contact > div", SUBIR);
    // En el celular las tarjetas se deslizan de costado: aparecen juntas, con la grilla.
    preparar(".public-home-team-grid", SUBIR_MAS, true);

    function mostrar(bloque, orden) {
        const grupo = grupos.get(bloque);
        grupos.delete(bloque);
        observador.unobserve(bloque);
        grupo.elementos.forEach(function (elemento, indice) {
            const demora = Math.min(orden + indice, 5) * 110;
            elemento.classList.remove("is-waiting");
            // Los pasos tienen su propia secuencia en animations.css.
            if (elemento.matches(".public-home-steps > li")) {
                elemento.classList.add("is-arriving");
                return;
            }
            elemento.animate(
                [
                    { opacity: 0, transform: grupo.desde },
                    { opacity: 1, transform: "none" },
                ],
                { duration: DURACION, delay: demora, easing: CURVA, fill: "backwards" }
            );
        });
        return grupo.elementos.length;
    }

    const observador = new IntersectionObserver(
        function (entradas) {
            let orden = 0;
            entradas.forEach(function (entrada) {
                if (entrada.isIntersecting && grupos.has(entrada.target)) {
                    orden += mostrar(entrada.target, orden);
                }
            });
        },
        { rootMargin: "0px 0px -10% 0px" }
    );
    grupos.forEach(function (_grupo, bloque) {
        observador.observe(bloque);
    });

    // Con el teclado, el foco nunca queda en un bloque que todavía no apareció.
    document.addEventListener("focusin", function (evento) {
        grupos.forEach(function (_grupo, bloque) {
            if (bloque.contains(evento.target)) {
                mostrar(bloque, 0);
            }
        });
    });
})();
