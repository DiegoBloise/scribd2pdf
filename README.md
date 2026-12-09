# scribd2pdf

Script que reconstroi um documento do Scribd em PDF. Voce passa **a URL** ou **um HTML salvo** e ele gera o PDF.

## O que ele faz

1. Abre a pagina em um Chromium controlado pelo Playwright.
2. Rola o visualizador para carregar todas as paginas, imagens e fontes.
3. Remonta um HTML limpo com o texto vetorial e as imagens originais.
4. Exporta esse HTML para PDF usando o motor de impressao do Chrome.

Funciona tanto com links (`https://www.scribd.com/document/...`) quanto com uma pagina salva do Scribd em HTML. No caso do HTML salvo, ele procura a URL do documento dentro do arquivo (`og:url` ou o JSON interno) e reabre a pagina ao vivo.

## Requisitos

- Python 3.10+
- Playwright + Chromium

Instalacao:

```bash
python3 -m pip install --user playwright
python3 -m playwright install chromium
```

> No Fedora/Linux, se o navegador do Playwright ja estiver no cache, o script o encontra automaticamente.

## Uso

```bash
python3 scribd2pdf.py "https://www.scribd.com/document/622268766/1-7-Kit-Sobrevivencia-Juliana-Vieira-2"
```

Saida: um PDF com o titulo do documento no diretorio atual.

Escolhendo o nome do arquivo:

```bash
python3 scribd2pdf.py "https://www.scribd.com/document/622268766/..." -o "meu-documento.pdf"
```

Usando uma pagina salva:

```bash
python3 scribd2pdf.py "pagina-salva.html" -o "documento.pdf"
```

## Opcoes

| Opcao | Descricao |
|---|---|
| `-o, --output` | Caminho do PDF de saida |
| `--chrome` | Caminho explicito para o Chrome/Chromium |
| `--workdir` | Diretorio de trabalho (padrao: temporario) |
| `--keep` | Mantem os arquivos intermediarios (HTML, imagens, fontes) |
| `--timeout` | Tempo maximo de carregamento em segundos (padrao: 300) |

## Exemplos uteis

Ver o que foi capturado (HTML, imagens, fontes):

```bash
python3 scribd2pdf.py "https://www.scribd.com/document/622268766/..." \
  --keep --workdir /tmp/scribd-doc
```

Testar em um documento grande:

```bash
python3 scribd2pdf.py "https://www.scribd.com/document/123456/..." \
  --timeout 600 -o "grande.pdf"
```

## Limitacoes

- A Scribd embaralha a codificacao das fontes. O **visual** do PDF fica correto, mas selecionar/copiar o texto pode retornar caracteres sem sentido.
- Documentos que exigem login/pagamento podem nao carregar todas as paginas.
- Para um HTML salvo, o script precisa da URL do documento ou de acesso a rede; um snapshot 100% offline pode nao ter todas as paginas/imagens.
- Use apenas em documentos que voce tem direito de acessar/baixar.

## Solucao de problemas

**"Playwright nao encontrado"**

```bash
python3 -m pip install --user playwright
python3 -m playwright install chromium
```

**"Nao foi possivel iniciar o Chromium"**

Passe o caminho do seu Chrome:

```bash
python3 scribd2pdf.py "URL" --chrome /usr/bin/google-chrome
```

**Faltaram paginas**

Aumente o timeout:

```bash
python3 scribd2pdf.py "URL" --timeout 600
```

**Quero ver o HTML intermediario**

```bash
python3 scribd2pdf.py "URL" --keep --workdir /tmp/scribd-doc
# abra /tmp/scribd-doc/build/document.html
```
