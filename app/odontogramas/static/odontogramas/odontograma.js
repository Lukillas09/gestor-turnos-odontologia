(function () {
    "use strict";

    const editor = document.querySelector("[data-odontograma]");
    const entrada = document.querySelector("#id_registros_dentales");
    const fuente = document.querySelector("#odontograma-datos");
    if (!editor || !entrada || !fuente) {
        return;
    }

    // El servidor define tipos, situaciones y vigentes, y vuelve a validar todo al guardar.
    const datos = JSON.parse(fuente.textContent);
    const situaciones = Object.keys(datos.situaciones).filter(function (codigo) {
        return Object.values(datos.tipos).some(function (tipo) {
            return tipo.situaciones.includes(codigo);
        });
    });
    const TAMANO_TACTIL = 44;
    const parte = function (nombre) {
        return editor.querySelector("[data-" + nombre + "]");
    };
    const barra = parte("barra");
    const ayuda = parte("ayuda");
    const aviso = parte("aviso");
    const detalle = parte("detalle");
    const detalleTitulo = parte("detalle-titulo");
    const ampliada = parte("ampliada");
    const piezas = Array.from(editor.querySelectorAll(".odonto-pieza"));
    const lugarDetalle = detalle.previousElementSibling;
    const enCelular = window.matchMedia("(max-width: 767px)");

    let registros = leerEntrada();
    let situacion = situaciones[0];
    let herramienta = "";
    let elegida = null;

    function leerEntrada() {
        try {
            const valor = JSON.parse(entrada.value || "[]");
            return Array.isArray(valor) ? valor : [];
        } catch (error) {
            return [];
        }
    }

    function crear(etiqueta, clase, texto) {
        const elemento = document.createElement(etiqueta);
        if (clase) {
            elemento.className = clase;
        }
        if (texto) {
            elemento.textContent = texto;
        }
        return elemento;
    }

    function boton(texto, accion, clase) {
        const elemento = crear("button", clase || "button button-secondary button-small", texto);
        elemento.type = "button";
        elemento.addEventListener("click", accion);
        return elemento;
    }

    function dibujoDe(pieza) {
        return piezas.find(function (elemento) {
            return Number(elemento.dataset.pieza) === pieza;
        });
    }

    function nombreCara(pieza, cara) {
        return dibujoDe(pieza).querySelector('[data-cara="' + cara + '"]').dataset.nombre;
    }

    function describir(registro) {
        const siglas = Array.from(registro.caras || "").map(function (cara) {
            return nombreCara(registro.pieza, cara).charAt(0).toUpperCase();
        });
        return (datos.tipos[registro.tipo].nombre + " " + siglas.join("")).trim();
    }

    function quitaPieza(registro) {
        return datos.tipos[registro.tipo].quitaPieza.includes(registro.situacion);
    }

    function cierreDe(id) {
        return registros.find(function (registro) {
            return registro.anterior === id;
        });
    }

    function previosDe(pieza) {
        return datos.vigentes.filter(function (registro) {
            return registro.pieza === pieza && !cierreDe(registro.id);
        });
    }

    function nuevosDe(pieza) {
        return registros.filter(function (registro) {
            return registro.pieza === pieza && registro.situacion !== "retirado";
        });
    }

    function visiblesDe(pieza) {
        const nuevos = nuevosDe(pieza);
        return nuevos.some(quitaPieza) ? nuevos : previosDe(pieza).concat(nuevos);
    }

    function informar(texto, esAviso) {
        ayuda.textContent = texto;
        ayuda.classList.toggle("es-aviso", Boolean(esAviso));
        aviso.textContent = texto;
    }

    function ayudar() {
        const tipo = datos.tipos[herramienta];
        ayuda.classList.remove("es-aviso");
        if (!tipo) {
            ayuda.textContent = "Elegí qué registrar. Sin nada elegido, tocar una pieza muestra lo que tiene.";
        } else if (tipo.porCara) {
            ayuda.textContent = tipo.nombre + ": tocá cada cara. Volvé a tocarla para deshacer.";
        } else {
            ayuda.textContent = tipo.nombre + ": tocá la pieza. Volvé a tocarla para deshacer.";
        }
    }

    // Adelanta el aviso que daría el servidor al guardar.
    function motivoDeRechazo(pieza, tipo, situacionNueva) {
        if (datos.tipos[tipo].quitaPieza.includes(situacionNueva)) {
            const otros = nuevosDe(pieza).some(function (registro) {
                return registro.tipo !== tipo && !datos.tipos[registro.tipo].sinPieza;
            });
            if (otros) {
                return "deshacé primero los otros cambios de esta atención.";
            }
        }
        if (!datos.tipos[tipo].sinPieza && visiblesDe(pieza).some(quitaPieza)) {
            return "no está en la boca. Si es un error, quitá ese registro.";
        }
        return "";
    }

    function aplicar(pieza, cara) {
        const tipo = datos.tipos[herramienta];
        const borrador = registros.find(function (registro) {
            return registro.pieza === pieza && registro.tipo === herramienta && registro.situacion === situacion;
        });
        const repetido = situacion !== "realizado" && previosDe(pieza).some(function (registro) {
            return registro.tipo === herramienta && registro.situacion === situacion
                && (!tipo.porCara || registro.caras.includes(cara));
        });

        let rechazo = "";
        if (repetido) {
            rechazo = "eso ya estaba registrado.";
        } else if (!borrador) {
            rechazo = motivoDeRechazo(pieza, herramienta, situacion);
        }

        if (rechazo) {
            mostrarDetalle();
            informar("Pieza " + pieza + ": " + rechazo, true);
            return;
        }

        if (!borrador) {
            registros.push({
                pieza: pieza,
                tipo: herramienta,
                situacion: situacion,
                caras: tipo.porCara ? cara : "",
                observacion: "",
                anterior: null,
            });
        } else if (tipo.porCara) {
            borrador.caras = Array.from(datos.ordenCaras).filter(function (codigo) {
                return borrador.caras.includes(codigo) !== (codigo === cara);
            }).join("");
            if (!borrador.caras) {
                descartar(borrador);
            }
        } else {
            descartar(borrador);
        }

        actualizar();
        informar("Pieza " + pieza + ": " + resumir(pieza) + ".");
    }

    function resumir(pieza) {
        return visiblesDe(pieza).map(function (registro) {
            return describir(registro) + " (" + datos.situaciones[registro.situacion].toLowerCase() + ")";
        }).join(", ") || "sin registros";
    }

    function descartar(registro) {
        registros = registros.filter(function (otro) {
            return otro !== registro;
        });
    }

    function pintar(elemento, pieza) {
        const visibles = visiblesDe(pieza);
        elemento.querySelectorAll("[data-cara]").forEach(function (cara) {
            const enCara = visibles.filter(function (registro) {
                return registro.caras.includes(cara.dataset.cara);
            });
            cara.toggleAttribute("data-a-tratar", enCara.some(function (registro) {
                return registro.situacion === "a_tratar";
            }));
            cara.toggleAttribute("data-hecho", enCara.some(function (registro) {
                return registro.situacion !== "a_tratar";
            }));
            cara.setAttribute("aria-label", "Pieza " + pieza + ", " + cara.dataset.nombre
                + (enCara.length ? ": " + enCara.map(describir).join(", ") : ""));
        });
        elemento.querySelectorAll("[data-marca]").forEach(function (marca) {
            const delTipo = visibles.filter(function (registro) {
                return registro.tipo === marca.dataset.marca;
            });
            const pendiente = delTipo.some(function (registro) {
                return registro.situacion === "a_tratar";
            });
            marca.dataset.estado = delTipo.length ? (pendiente ? "a_tratar" : "hecho") : "";
        });
        elemento.toggleAttribute("data-falta", visibles.some(quitaPieza));
    }

    function filaRegistro(registro, conPieza) {
        const esNuevo = registro.id === undefined;
        const fila = crear("div", "odonto-registro" + (esNuevo ? " es-nuevo" : ""));
        const muestra = crear("i", "odonto-muestra"
            + (registro.situacion === "a_tratar" ? " es-a-tratar" : "")
            + (registro.situacion === "retirado" ? " es-quitado" : ""));
        muestra.setAttribute("aria-hidden", "true");
        const texto = crear("div");
        texto.append(crear("strong", "", (conPieza ? registro.pieza + " · " : "") + describir(registro)));
        texto.append(crear("span", "", datos.situaciones[registro.situacion]
            + (esNuevo ? " · en esta atención" : " · asiento " + registro.asiento + ", " + registro.fecha)));
        if (registro.observacion) {
            texto.append(crear("span", "", registro.observacion));
        }
        const acciones = crear("div", "odonto-registro-acciones");
        fila.append(muestra, texto, acciones);

        if (esNuevo) {
            if (registro.situacion !== "retirado") {
                acciones.append(boton(registro.observacion ? "Cambiar nota" : "Agregar nota", function () {
                    pedirTexto(fila, acciones, "Nota", registro.observacion, false, function (nota) {
                        registro.observacion = nota;
                    });
                }));
            }
            acciones.append(boton("Deshacer", function () {
                descartar(registro);
                terminarAccion("Pieza " + registro.pieza + ": cambio deshecho.");
            }));
            return fila;
        }

        if (registro.situacion === "a_tratar") {
            datos.tipos[registro.tipo].resultados.forEach(function (resultado) {
                acciones.append(boton("Hecho: " + datos.tipos[resultado].nombre.toLowerCase(), function () {
                    resolver(registro, resultado);
                }));
            });
        }
        acciones.append(boton("Quitar", function () {
            pedirTexto(fila, acciones, "¿Por qué se quita?", "", true, function (motivo) {
                registros.push({
                    pieza: registro.pieza,
                    tipo: registro.tipo,
                    situacion: "retirado",
                    caras: registro.caras,
                    observacion: motivo,
                    anterior: registro.id,
                });
            });
        }));
        return fila;
    }

    function resolver(registro, resultado) {
        const rechazo = motivoDeRechazo(registro.pieza, resultado, "realizado");
        if (rechazo) {
            informar("Pieza " + registro.pieza + ": " + rechazo, true);
            return;
        }
        registros.push({
            pieza: registro.pieza,
            tipo: resultado,
            situacion: "realizado",
            caras: datos.tipos[resultado].porCara ? registro.caras : "",
            observacion: "",
            anterior: registro.id,
        });
        terminarAccion("Pieza " + registro.pieza + ": " + datos.tipos[resultado].nombre.toLowerCase() + " registrada como hecha.");
    }

    function pedirTexto(fila, acciones, etiqueta, valor, obligatorio, guardar) {
        const caja = crear("div", "odonto-registro-nota");
        const label = crear("label", "", etiqueta);
        const campo = crear("input");
        const error = crear("p", "field-error");
        campo.type = "text";
        campo.maxLength = 200;
        campo.value = valor;
        campo.id = "odonto-nota-" + Math.random().toString(36).slice(2);
        error.id = campo.id + "-error";
        error.setAttribute("aria-live", "polite");
        campo.setAttribute("aria-describedby", error.id);
        label.htmlFor = campo.id;

        function confirmar() {
            const texto = campo.value.trim();
            if (obligatorio && !texto) {
                error.textContent = "Escribí el motivo.";
                campo.focus();
                return;
            }
            guardar(texto);
            terminarAccion("Cambio registrado.");
        }

        campo.addEventListener("keydown", function (evento) {
            // Enter dentro del formulario guardaría la entrada completa.
            if (evento.key === "Enter") {
                evento.preventDefault();
                confirmar();
            }
        });
        const botones = crear("div", "odonto-registro-acciones");
        botones.append(boton("Guardar", confirmar), boton("Cancelar", function () {
            caja.remove();
            acciones.hidden = false;
            acciones.querySelector("button").focus();
        }));
        caja.append(label, campo, error, botones);
        acciones.hidden = true;
        fila.append(caja);
        campo.focus();
    }

    function terminarAccion(texto) {
        actualizar();
        informar(texto);
        // El botón usado ya no existe: el foco vuelve a un lugar conocido.
        if (elegida === null) {
            editor.querySelector("#odonto-cambios-titulo").focus();
        } else {
            detalleTitulo.focus({ preventScroll: true });
        }
    }

    function llenar(contenedor, filas, vacio) {
        contenedor.replaceChildren.apply(contenedor, filas.length ? filas : [crear("p", "odonto-ayuda", vacio)]);
    }

    function mostrarDetalle() {
        detalle.hidden = elegida === null;
        piezas.forEach(function (elemento) {
            elemento.classList.toggle("es-elegida", Number(elemento.dataset.pieza) === elegida);
        });
        if (elegida === null) {
            return;
        }
        detalleTitulo.textContent = "Pieza " + elegida;
        if (Number(ampliada.dataset.pieza) !== elegida) {
            const copia = dibujoDe(elegida).querySelector("svg").cloneNode(true);
            copia.querySelectorAll("[data-cara]").forEach(function (cara) {
                cara.setAttribute("tabindex", "0");
            });
            ampliada.dataset.pieza = elegida;
            ampliada.replaceChildren(copia);
        }
        pintar(ampliada, elegida);
        llenar(parte("detalle-lista"), visiblesDe(elegida).map(function (registro) {
            return filaRegistro(registro, false);
        }), "Sin registros.");
    }

    function actualizar() {
        entrada.value = JSON.stringify(registros);
        piezas.forEach(function (elemento) {
            pintar(elemento, Number(elemento.dataset.pieza));
        });
        mostrarDetalle();
        llenar(parte("cambios"), registros.map(function (registro) {
            return filaRegistro(registro, true);
        }), "Todavía no registraste cambios.");
        llenar(parte("pendientes"), datos.vigentes.filter(function (registro) {
            return registro.situacion === "a_tratar" && !cierreDe(registro.id);
        }).map(function (registro) {
            return filaRegistro(registro, true);
        }), "No hay tratamientos pendientes.");
    }

    function mostrarHerramientas() {
        const contenedorSituaciones = parte("situaciones");
        const contenedorHerramientas = parte("herramientas");
        contenedorSituaciones.replaceChildren();
        contenedorHerramientas.replaceChildren();

        situaciones.forEach(function (codigo) {
            const texto = codigo === "realizado" ? "Hecho acá" : datos.situaciones[codigo];
            const elemento = boton(texto, function () {
                situacion = codigo;
                if (herramienta && !datos.tipos[herramienta].situaciones.includes(codigo)) {
                    herramienta = "";
                }
                mostrarHerramientas();
                editor.querySelector('[data-situacion="' + codigo + '"]').focus();
            }, "odonto-opcion");
            elemento.dataset.situacion = codigo;
            elemento.setAttribute("aria-pressed", String(codigo === situacion));
            contenedorSituaciones.append(elemento);
        });
        Object.keys(datos.tipos).forEach(function (codigo) {
            const tipo = datos.tipos[codigo];
            if (!tipo.situaciones.includes(situacion)) {
                return;
            }
            const elemento = boton(tipo.nombre, function () {
                herramienta = herramienta === codigo ? "" : codigo;
                mostrarHerramientas();
                editor.querySelector('[data-herramienta="' + codigo + '"]').focus();
            }, "odonto-opcion");
            elemento.dataset.herramienta = codigo;
            elemento.setAttribute("aria-pressed", String(codigo === herramienta));
            contenedorHerramientas.append(elemento);
        });
        ayudar();
    }

    // En el celular la pieza ampliada se abre debajo de su fila, sin salir del dibujo.
    function ubicarDetalle() {
        const lugar = enCelular.matches && elegida !== null
            ? dibujoDe(elegida).closest(".odonto-arcada")
            : lugarDetalle;
        if (detalle.previousElementSibling !== lugar) {
            lugar.after(detalle);
        }
    }

    function tocar(contenedor, cara) {
        const pieza = Number(contenedor.dataset.pieza);
        const tipo = datos.tipos[herramienta];
        const ancho = contenedor.querySelector("svg").getBoundingClientRect().width;
        elegida = pieza;
        ubicarDetalle();

        if (!tipo) {
            mostrarDetalle();
        } else if (!tipo.porCara) {
            aplicar(pieza, "");
        } else if (cara && ancho >= TAMANO_TACTIL) {
            aplicar(pieza, cara.dataset.cara);
        } else {
            // En el celular las caras son más chicas que un dedo: se marcan en la pieza ampliada.
            mostrarDetalle();
            informar("Pieza " + pieza + ": tocá la cara en el dibujo ampliado.");
            detalle.scrollIntoView({ block: "nearest" });
        }
    }

    editor.addEventListener("click", function (evento) {
        const contenedor = evento.target.closest("[data-pieza]");
        if (contenedor) {
            tocar(contenedor, evento.target.closest("[data-cara]"));
        }
    });

    // Las piezas son una sola parada de Tab: con las flechas se recorren piezas y caras.
    editor.addEventListener("keydown", function (evento) {
        const cara = evento.target.closest("[data-cara]");
        if (!cara) {
            return;
        }
        const contenedor = cara.closest("[data-pieza]");
        if (evento.key === "Enter" || evento.key === " ") {
            evento.preventDefault();
            tocar(contenedor, cara);
            return;
        }
        if (contenedor === ampliada) {
            return;
        }
        const visibles = piezas.filter(function (elemento) {
            return elemento.getClientRects().length > 0;
        });
        const indice = visibles.indexOf(contenedor);
        const caras = Array.from(contenedor.querySelectorAll("[data-cara]"));
        const posicion = caras.indexOf(cara);
        let destino = null;
        if (evento.key === "ArrowRight" && indice < visibles.length - 1) {
            destino = visibles[indice + 1].querySelectorAll("[data-cara]")[posicion];
        } else if (evento.key === "ArrowLeft" && indice > 0) {
            destino = visibles[indice - 1].querySelectorAll("[data-cara]")[posicion];
        } else if (evento.key === "ArrowDown") {
            destino = caras[(posicion + 1) % caras.length];
        } else if (evento.key === "ArrowUp") {
            destino = caras[(posicion + caras.length - 1) % caras.length];
        }
        if (destino) {
            evento.preventDefault();
            cara.setAttribute("tabindex", "-1");
            destino.setAttribute("tabindex", "0");
            destino.focus();
        }
    });

    enCelular.addEventListener("change", ubicarDetalle);
    piezas[0].querySelector("[data-cara]").setAttribute("tabindex", "0");
    barra.hidden = false;
    parte("resumen").hidden = false;
    mostrarHerramientas();
    actualizar();
})();
