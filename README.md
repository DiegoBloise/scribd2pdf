# scribd2pdf

Script que reconstroi um documento do Scribd em PDF. Voce passa **a URL** ou **um HTML salvo** e ele gera o PDF com a aparencia original **e com o texto selecionavel/copiavel correto**.

## O que ele faz

1. Abre a pagina em um Chromium controlado pelo Playwright.
2. Rola o visualizador para carregar todas as paginas, imagens e fontes.
3. Remonta um HTML limpo com o texto vetorial e as imagens originais.
4. Remove o embaralhamento de glifos das fontes subset do Scribd.
5. Exporta esse HTML para PDF usando o motor de impressao do Chrome.

Funciona tanto com links (`https://www.scribd.com/document/...`) quanto com uma pagina salva do Scribd em HTML. No caso do HTML salvo, ele procura a URL do documento dentro do arquivo (`og:url` ou o JSON interno) e reabre a pagina ao vivo.

## Como o texto e desembaralhado

A Scribd nao troca os desenhos dos glifos: ela troca o `cmap` da fonte. O codepoint que deveria ser `A` aponta para o desenho de outra letra. O PDF parece normal, mas o texto copiado sai sem sentido.

O `deobfuscate.py`:

1. Renderiza cada glifo da fonte subset e compara a forma com as letras da **Carlito** (clone metrico da Calibri, usada no documento).
2. Casa cada codepoint embaralhado com o caractere cujo desenho realmente corresponde.
3. Corrige acentos ambiguos (`ó`/`ô`/`õ`, `á`/`ã`, ...) usando um dicionario pt-BR e o `hunspell`.
4. Reescreve o texto do HTML com os caracteres reais.
5. Reconstroi o `cmap` da fonte como `caractere real -> glifo`.

Os contornos nao sao alterados, entao o visual continua identico. Apenas a camada de texto muda.

## Requisitos

- Python 3.10+
- Playwright + Chromium
- Dependencias Python: `fonttools`, `numpy`, `pillow`, `lap`, `brotli`
- Opcional: `hunspell` (melhora a correcao de acentos; sem ele o script usa apenas os radicais do dicionario)

Instalacao:

```bash
python3 -m pip install --user -r requirements.txt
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
| `--no-deobfuscate` | Nao corrige o embaralhamento (texto fica ilegivel) |

## Exemplos uteis

Ver o que foi capturado e o HTML ja decodificado:

```bash
python3 scribd2pdf.py "https://www.scribd.com/document/622268766/..." \
  --keep --workdir /tmp/scribd-doc
```

Testar em um documento grande:

```bash
python3 scribd2pdf.py "https://www.scribd.com/document/123456/..." \
  --timeout 600 -o "grande.pdf"
```

Rodar apenas o deembaralhador em um build existente:

```bash
python3 deobfuscate.py /tmp/scribd-doc/build
```

## Dados embutidos

- `data/fonts/carlito*.ttf`: fontes de referencia Carlito, licenca SIL Open Font License 1.1.
- `data/pt_BR.dic.gz` e `data/pt_BR.aff.gz`: dicionario VERO pt-BR (LGPLv3 / MPL), descompactados sob demanda em `~/.cache/scribd2pdf/`.

## Limitacoes

- O deembaralhamento por forma assume fontes do tipo Calibri/Carlito (caso tipico dos documentos da Scribd). Fontes muito diferentes sao detectadas e mantidas intactas, em vez de corrompidas.
- O conjunto de caracteres cobre Latin-1/acentos do portugues. Outros alfabetos ou simbolos nao sao remapeados.
- A correcao de acentos depende do dicionario; nomes proprios e termos tecnicos podem ficar sem acento ou com um acento plausivel.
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

**O texto ainda saiu estranho**

Confira se o build tem fontes e se o `deobfuscate.py` conseguiu analisar todas:

```bash
python3 scribd2pdf.py "URL" --keep --workdir /tmp/scribd-doc
python3 deobfuscate.py /tmp/scribd-doc/build
```

Se aparecer `casamento fraco`, a fonte nao parece ser uma variante da Calibri e foi mantida intacta de proposito.

**Quero ver o HTML intermediario**

```bash
python3 scribd2pdf.py "URL" --keep --workdir /tmp/scribd-doc
# abra /tmp/scribd-doc/build/document.html
```
