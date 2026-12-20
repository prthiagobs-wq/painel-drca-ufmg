# Painel de Processos Seletivos — DRCA / UFMG (EBAP & Graduação)

Painel web interativo com atualização automática diária às **08:00 (horário de Brasília)** via **GitHub Actions** e publicado gratuitamente no **GitHub Pages**.

- **Zero instalação no PC do trabalho:** basta abrir o link no navegador (Chrome/Edge) ou no celular.
- **Fontes monitoradas automaticamente:**
  - Educação Básica (EBAP): https://www.ufmg.br/drca/educacao-basica-ebap/
  - Graduação: https://www.ufmg.br/drca/graduacao/
  - Calendário Escolar UFMG (Dezembro/2026 + Ano Letivo 2027 + Janeiro/2028)

---

## Como colocar no ar em 3 minutos (Passo a Passo)

1. Crie uma conta gratuita em https://github.com (se ainda não tiver).
2. Clique em **New repository** (Novo repositório):
   - Nome sugerido: `painel-drca-ufmg`
   - Marque como **Public** (necessário para GitHub Pages gratuito — todos os dados são públicos do site da UFMG).
   - Clique em **Create repository**.
3. Envie o conteúdo desta pasta (`painel_drca_github/`) para o repositório (pelo Git ou clicando em *uploading an existing file* no GitHub — lembrando de incluir a pasta `.github/workflows/atualizar_painel.yml` e a pasta `docs/`).
4. Ative o **GitHub Pages**:
   - No repositório, vá em **Settings → Pages**.
   - Em **Source**, deixe `Deploy from a branch`.
   - Em **Branch**, selecione `main` e a pasta **`/docs`**, e clique em **Save**.
5. Ative a permissão do robô de atualização:
   - Vá em **Settings → Actions → General**.
   - Em **Workflow permissions**, marque **Read and write permissions** e clique em **Save**.
6. Pronto! Em ~1 minuto seu link estará no ar em:
   `https://<seu-usuario>.github.io/painel-drca-ufmg/`
   - Compartilhe esse link com seus colegas do trabalho!
   - Todo dia às **08:00** o robô atualiza o site sozinho.
   - Se quiser forçar uma atualização fora de hora, basta ir na aba **Actions → Atualizar Painel DRCA UFMG → Run workflow**.
