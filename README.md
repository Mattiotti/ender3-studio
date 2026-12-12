# Ender 3 Studio

Programa para controlar a Creality Ender-3 Pro pelo cabo USB, sem usar o menu
nem o botão seletor da impressora. A interface abre como uma janela de
aplicativo e funciona sem internet.

![Painel durante uma impressão pelo cartão de memória](docs/painel.png)

## Telas

Capturas feitas com a impressora conectada e imprimindo.

| Temperatura | Nivelamento |
|---|---|
| ![Temperatura e ventoinha](docs/temperatura.png) | ![Malha da mesa e Z-offset](docs/nivelamento.png) |

Tema escuro:

![Painel no tema escuro](docs/painel-escuro.png)

## Funções

- **Painel:** temperaturas, gráfico, andamento da impressão e ações rápidas
- **Movimento:** eixos X/Y/Z, Home e atalhos de teclado
- **Temperatura:** pré-aquecimento por material e ventoinha da peça
- **Filamento:** extrudar, retrair e troca passo a passo
- **Nivelamento:** teste do papel, malha medida pelo sensor e Z-offset
- **Imprimir:** pelo cartão de memória ou pelo USB
- **Salvar no cartão:** copia um `.gcode` do computador para o cartão pelo cabo
  USB e, se quiser, começa a imprimir. Depois da cópia, o computador pode ser
  desligado
- **Console:** mensagens da impressora e envio de G-code
- **Proteção:** durante a impressão, movimento, Home, filamento, nivelamento e
  desligar aquecedores ficam bloqueados

## Configuração usada no desenvolvimento

| Item | Valor |
|---|---|
| Impressora | Creality Ender-3 Pro |
| Placa | Creality Silent V4.2.7, 32 bits |
| Firmware | Marlin da Creality (`Marlin Creality 3D`), versão não identificada |
| Sensor de nivelamento | presente, modelo não identificado |
| Malha | bilinear 3×3 (definida no firmware) |
| Conexão | USB com chip CH340, 115200 baud |
| Sistema | Windows 11, Python 3.11 |

Outras placas e firmwares podem se comportar de forma diferente. As posições de
nivelamento consideram uma mesa de 235 × 235 mm.

## Instalação

1. Instale o [Python 3](https://www.python.org/downloads/).
2. Na pasta do projeto, instale a dependência:

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. Ligue a impressora ao computador pelo USB. Se nenhuma porta COM nova
   aparecer, instale o driver do CH340.

## Uso

Feche o Cura, o Pronterface ou qualquer programa que use a impressora e dê dois
cliques em `Abrir Ender 3 Studio.bat`. O programa procura uma porta com chip
CH340 e conecta sozinho.

Para rodar só o servidor, sem abrir a janela:

```powershell
python ender3_studio.py --no-browser
```

Depois abra <http://127.0.0.1:8765>. O servidor só aceita conexões do próprio
computador.

## Limitações conhecidas

- O firmware testado não tem `EMERGENCY_PARSER`: a parada de emergência pode
  esperar o comando em andamento terminar. Em perigo, desligue a impressora da
  tomada.
- Depois de uma parada de emergência, é preciso desligar e ligar a impressora;
  reconectar o USB não basta na placa testada.
- O relatório automático de temperatura (`M155`) chega com caracteres
  duplicados nesse firmware, por isso o programa consulta com `M105`.
- Os arquivos do cartão aparecem apenas com nomes curtos (`PIRAMI~1.GCO`).
- A porcentagem da ventoinha mostra o último valor definido no programa, não o
  que o G-code da peça definiu.
- Durante a impressão pelo cartão, a posição X/Y/Z mostrada não é atualizada.
- Na impressão direta pelo USB, o computador precisa ficar ligado até o fim.
- A cópia para o cartão é lenta: cerca de 5 KB/s, ou 3 a 4 minutos por MB. Os
  comentários do G-code são removidos e o arquivo recebe um nome curto.
- O Home (`G28`) pode desativar a malha. Para usá-la ao imprimir, coloque
  `M420 S1` depois do `G28` no G-code inicial do fatiador.

## Estrutura

- `ender3_studio.py`: comunicação serial e servidor local
- `ui/index.html`: interface
- `docs/`: imagens do README
- `Abrir Ender 3 Studio.bat`: atalho para Windows
