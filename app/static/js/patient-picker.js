(function () {
    "use strict";

    const DEMORA_MS = 300;
    const MINIMO = 2;

    document.querySelectorAll("[data-buscador-paciente]").forEach(function (campo) {
        const valor = campo.querySelector("input[name='paciente']");
        const elegido = campo.querySelector("[data-paciente-elegido]");
        const nombre = campo.querySelector("[data-paciente-nombre]");
        const detalle = campo.querySelector("[data-paciente-detalle]");
        const cambiar = campo.querySelector("[data-paciente-cambiar]");
        const busqueda = campo.querySelector("[data-paciente-busqueda]");
        const texto = busqueda.querySelector("input");
        const resultados = campo.querySelector("[data-paciente-resultados]");
        const estado = campo.querySelector("[data-paciente-estado]");
        const ayuda = estado.textContent;
        // "Buscar horarios" recarga la página: se lleva al paciente para no perderlo.
        const valorEnBusqueda = document.querySelector("[data-horarios-search] input[name='paciente']");
        let espera = null;
        let pedido = null;

        function guardar(id) {
            valor.value = id;
            if (valorEnBusqueda) {
                valorEnBusqueda.value = id;
            }
        }

        function mostrar(hayElegido) {
            elegido.hidden = !hayElegido;
            busqueda.hidden = hayElegido;
        }

        function elegir(paciente) {
            guardar(paciente.id);
            nombre.textContent = paciente.nombre;
            detalle.textContent = paciente.detalle;
            mostrar(true);
            cambiar.focus();
        }

        function crearResultado(paciente) {
            const item = document.createElement("li");
            const boton = document.createElement("button");
            const titulo = document.createElement("strong");
            const datos = document.createElement("span");

            boton.type = "button";
            titulo.textContent = paciente.nombre;
            datos.textContent = paciente.detalle;
            boton.append(titulo, datos);
            boton.addEventListener("click", function () {
                elegir(paciente);
            });
            item.append(boton);
            return item;
        }

        async function buscar() {
            const consulta = texto.value.trim();

            if (consulta.length < MINIMO) {
                return;
            }

            pedido = new AbortController();
            const actual = pedido;
            const datos = new FormData();
            datos.set("q", consulta);
            estado.textContent = "Buscando…";

            try {
                // Va por POST para que el nombre o el DNI no queden en la dirección ni en los registros.
                const respuesta = await fetch(campo.dataset.url, {
                    method: "POST",
                    body: datos,
                    headers: {
                        "Accept": "application/json",
                        "X-CSRFToken": campo.closest("form").elements.namedItem("csrfmiddlewaretoken").value,
                    },
                    signal: actual.signal,
                });
                const contenido = await respuesta.json();
                resultados.replaceChildren(...contenido.pacientes.map(crearResultado));
                estado.textContent = contenido.mensaje;
            } catch (error) {
                if (error.name !== "AbortError") {
                    estado.textContent = "No se pudo buscar. Probá de nuevo.";
                }
            }
        }

        texto.addEventListener("input", function () {
            clearTimeout(espera);
            if (pedido) {
                pedido.abort();
            }
            resultados.replaceChildren();
            estado.textContent = ayuda;
            espera = setTimeout(buscar, DEMORA_MS);
        });

        texto.addEventListener("keydown", function (evento) {
            if (evento.key !== "Enter") {
                return;
            }
            // Enter no guarda el turno a medio cargar: lleva al primer resultado.
            evento.preventDefault();
            const primero = resultados.querySelector("button");
            if (primero) {
                primero.focus();
            }
        });

        cambiar.addEventListener("click", function () {
            guardar("");
            mostrar(false);
            texto.focus();
            texto.select();
        });
    });
})();
