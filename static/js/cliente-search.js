(() => {
  const search = document.getElementById('buscar-cliente');
  const select = document.getElementById('cliente');
  if (!search || !select) return;

  const opciones = [...select.options].filter(opcion => opcion.value);
  const normalizar = texto => texto.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

  search.addEventListener('input', () => {
    const consulta = normalizar(search.value.trim());
    opciones.forEach(opcion => {
      opcion.hidden = Boolean(consulta) && !normalizar(opcion.textContent).includes(consulta);
    });
    if (select.selectedOptions[0] && select.selectedOptions[0].hidden) {
      select.value = '';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    }
  });
})();
