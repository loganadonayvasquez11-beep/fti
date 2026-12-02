(() => {
  const search = document.getElementById('buscar-cliente');
  const select = document.getElementById('cliente');
  const suggestions = document.getElementById('sugerencias-clientes');
  if (!search || !select || !suggestions) return;

  const opciones = [...select.options].filter(opcion => opcion.value);
  const normalizar = texto => texto.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

  function ocultarSugerencias() {
    suggestions.hidden = true;
    search.setAttribute('aria-expanded', 'false');
  }

  function mostrarSugerencias() {
    const consulta = normalizar(search.value.trim());
    suggestions.replaceChildren();
    if (!consulta) {
      ocultarSugerencias();
      return;
    }

    const coincidencias = opciones.filter(opcion =>
      normalizar(opcion.textContent).includes(consulta)
    ).slice(0, 10);
    coincidencias.forEach(opcion => {
      const boton = document.createElement('button');
      boton.type = 'button';
      boton.className = 'sugerencia-cliente';
      boton.setAttribute('role', 'option');
      boton.textContent = opcion.textContent.trim();
      boton.addEventListener('click', () => {
        select.value = opcion.value;
        search.value = opcion.textContent.trim();
        select.dispatchEvent(new Event('change', { bubbles: true }));
        ocultarSugerencias();
      });
      suggestions.append(boton);
    });
    if (!coincidencias.length) {
      const vacio = document.createElement('span');
      vacio.className = 'sugerencia-vacia';
      vacio.textContent = 'No se encontraron clientes.';
      suggestions.append(vacio);
    }
    suggestions.hidden = false;
    search.setAttribute('aria-expanded', 'true');
  }

  const seleccionado = select.selectedOptions[0];
  if (seleccionado && seleccionado.value) search.value = seleccionado.textContent.trim();

  search.addEventListener('input', () => {
    select.value = '';
    mostrarSugerencias();
  });
  search.addEventListener('focus', mostrarSugerencias);
  select.addEventListener('change', () => {
    const opcion = select.selectedOptions[0];
    if (opcion && opcion.value) search.value = opcion.textContent.trim();
  });
  search.addEventListener('keydown', event => {
    if (event.key === 'Escape') ocultarSugerencias();
  });
  document.addEventListener('click', event => {
    if (!suggestions.contains(event.target) && event.target !== search) ocultarSugerencias();
  });
})();
