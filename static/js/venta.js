

(() => {
  const form = document.getElementById('venta-form');
  if (!form) return;

  const filas = [...form.querySelectorAll('tr.linea')];
  const fmt = n => n.toLocaleString('es-VE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const r2 = n => Math.round(n * 100) / 100;
  const ivaPorcentaje = Number(form.dataset.ivaPorcentaje) || 0;
  const aplicaIva = () => form.querySelector('[name=iva_aplicado]:checked').value === '1';
  const esCredito = () => form.querySelector('[name=tipo_pago]:checked').value === 'credito';
  let totalUsd = 0;


  const precioLista = tr => r2(parseFloat(tr.dataset.mayor) || 0);


  function marcarEditado(tr) {
    const lst = parseFloat(tr.dataset.lista);
    const p = parseFloat(tr.querySelector('.precio').value);
    const dif = !isNaN(lst) && !isNaN(p) && Math.abs(p - lst) > 0.004;
    tr.dataset.editado = dif ? '1' : '';
    tr.classList.toggle('modificado', dif);
    tr.querySelector('.lista-info').textContent = dif ? `Precio base: ${fmt(lst)}` : '';
  }


  function recalcular() {
    let subtotal = 0;
    filas.forEach(tr => {
      tr.dataset.lista = precioLista(tr);
      const inp = tr.querySelector('.precio');
      let valor = (inp.value || '').trim();
      if (!tr.dataset.editado && valor === '') {
        valor = Number(tr.dataset.lista).toFixed(2);
        inp.value = valor;
      }
      const precio = valor === '' ? 0 : parseFloat(valor.replace(',', '.')) || 0;
      marcarEditado(tr);
      const c = parseFloat(tr.querySelector('.cant').value) || 0;
      const s = r2(c * precio);
      subtotal += s;
      tr.querySelector('.sub').textContent = fmt(s);
      const stock = parseFloat(tr.dataset.stock);
      const aviso = tr.querySelector('.stock-info');
      aviso.textContent = c > stock ? 'Supera el stock disponible' : '';
      aviso.classList.toggle('neg', c > stock);
    });
    subtotal = r2(subtotal);
    const descuentoPorcentaje = parseInt(document.getElementById('descuento').value, 10) || 0;
    const desc = r2(subtotal * descuentoPorcentaje / 100);
    const baseImponible = Math.max(r2(subtotal - desc), 0);
    const iva = aplicaIva() ? r2(baseImponible * ivaPorcentaje / 100) : 0;
    const total = r2(baseImponible + iva);
    document.getElementById('t-sub').textContent = fmt(subtotal);
    document.getElementById('t-descuento-porcentaje').textContent = descuentoPorcentaje;
    document.getElementById('t-descuento').textContent = fmt(desc);
    document.getElementById('t-iva').textContent = fmt(iva);
    document.getElementById('fila-iva').hidden = !aplicaIva();
    document.getElementById('t-total').textContent = fmt(total);
    totalUsd = total;
    actualizarPlazo();
  }


  function actualizarPlazo() {
    const opt = document.getElementById('cliente').selectedOptions[0];
    const fijo = opt ? (parseInt(opt.dataset.dias, 10) || 0) : 0;
    const auto = totalUsd < 250 ? 15 : (totalUsd < 600 ? 20 : 30);
    const diasManual = form.querySelector('[name=dias_credito]');
    const plazoManual = diasManual ? diasManual.value.trim() : '';
    document.getElementById('plazo-texto').textContent = plazoManual
      ? `${plazoManual} días (definidos por el administrador)`
      : fijo > 0 ? `${fijo} días (fijado por el administrador)` : `${auto} días`;
  }


  function actualizarPago() {
    const cred = esCredito();
    ['campo-dias', 'campo-inicial', 'aviso-credito'].forEach(id => { document.getElementById(id).style.display = cred ? '' : 'none'; });
    if (!cred) document.getElementById('cuota-inicial').value = '0';
  }

  filas.forEach(tr => {
    const cantidad = tr.querySelector('.cant');
    cantidad.addEventListener('input', recalcular);
    cantidad.addEventListener('change', () => {
      if (cantidad.value === '0') {
        tr.querySelector('[name="producto_id"]').click();
      }
    });
    tr.querySelector('.precio').addEventListener('input', () => { tr.dataset.editado = '1'; recalcular(); });
  });
  form.querySelectorAll('[name=tipo_pago]').forEach(r => r.addEventListener('change', actualizarPago));
  form.querySelectorAll('[name=iva_aplicado]').forEach(r => r.addEventListener('change', recalcular));
  document.getElementById('descuento').addEventListener('input', recalcular);
  document.getElementById('cliente').addEventListener('change', actualizarPlazo);
  const diasManual = form.querySelector('[name=dias_credito]');
  if (diasManual) diasManual.addEventListener('input', actualizarPlazo);


  recalcular();
  actualizarPago();
})();
