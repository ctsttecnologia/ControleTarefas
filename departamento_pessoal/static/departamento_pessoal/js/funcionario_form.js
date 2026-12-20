
document.addEventListener('DOMContentLoaded', () => {
    'use strict';

    // ─── Preview da foto ───────────────────────────────
    const input = document.getElementById('foto-input');
    const img = document.getElementById('photo-preview-img');
    const icon = document.getElementById('photo-preview-icon');
    const erro = document.getElementById('photo-client-error');

    if (input && img && icon) {
        const MAX_MB = 5;
        const TIPOS = ['image/jpeg', 'image/png'];
        const srcOriginal = img.getAttribute('src');

        const mostrarIcone = () => { img.classList.add('d-none'); icon.classList.remove('d-none'); };
        const mostrarImg = (src) => { img.src = src; img.classList.remove('d-none'); icon.classList.add('d-none'); };
        const setErro = (msg) => {
            if (!erro) return;
            erro.textContent = msg || '';
            erro.classList.toggle('d-none', !msg);
        };

        img.addEventListener('error', mostrarIcone);

        input.addEventListener('change', () => {
            setErro('');
            const file = input.files[0];
            if (!file) { srcOriginal ? mostrarImg(srcOriginal) : mostrarIcone(); return; }
            if (!TIPOS.includes(file.type)) { setErro('Formato inválido. Use JPG ou PNG.'); input.value = ''; return; }
            if (file.size > MAX_MB * 1024 * 1024) { setErro(`Arquivo maior que ${MAX_MB} MB.`); input.value = ''; return; }

            const reader = new FileReader();
            reader.onload = (e) => mostrarImg(e.target.result);
            reader.readAsDataURL(file);
        });
    }

    // ─── Data de demissão conforme status ──────────────
    const status = document.getElementById('id_status');
    const demissao = document.getElementById('id_data_demissao');

    if (status && demissao) {
        const toggle = () => {
            const ativo = status.value === 'ATIVO';
            demissao.disabled = ativo;
            if (ativo) demissao.value = '';
        };
        status.addEventListener('change', toggle);
        toggle();
    }
});

