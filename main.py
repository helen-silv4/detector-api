"""API do sistema de monitoramento de resíduos sólidos (FastAPI).

Expõe as rotas de teste, decolagem, controle manual, pouso, transmissão de
vídeo com detecção e registro e consulta das ocorrências. Mantém uma única
instância de ``djitellopy.Tello`` (padrão Singleton), compartilhada por todas
as rotas, para que dois objetos não disputem as portas UDP do drone.

Attributes:
    drone_global (djitellopy.Tello): instância única do drone.
    DRONE_MODE (str): ``"real"`` para usar o Tello ou ``"mock"`` para
        respostas simuladas nas rotas de teste.
    DIRETORIO_IMAGENS (str): pasta ``capturas``, onde ficam as imagens das
        infrações, publicada em ``/imagens``.

Note:
    O CORS aceita apenas a origem ``http://localhost:4200`` (interface
    Angular). A API não tem autenticação (RNF06, caso de teste CT13).

Example:
    Para iniciar a API na porta 8000::

        uvicorn main:app --port 8000
"""

import logging
import os
import re
import time

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import cv2
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session
from djitellopy import Tello

from deteccao_stream import definir_origem, gerar_stream_deteccao, obter_captura

from database import engine, get_db, Base
import crud
import models  # noqa: F401 — registra os modelos na Base
from models import Deteccao

Base.metadata.create_all(bind=engine)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Instância global (Singleton) do drone — compartilhada entre todas as rotas
# para evitar conflito de portas UDP ao criar múltiplos Tello().
# ---------------------------------------------------------------------------
drone_global = Tello()

app = FastAPI(title="Drone Waste Monitoring - API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:4200"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DRONE_MODE = "real"  # mock ou real

# ---------------------------------------------------------------------------
# Arquivos estáticos — imagens das infrações
# O caminho gravado no banco segue o padrão "capturas/drone_frame_<ts>.jpg",
# portanto a pasta "capturas" (ao lado deste arquivo) é exposta em /imagens.
# Ex.: capturas/drone_frame_123.jpg -> http://localhost:8000/imagens/drone_frame_123.jpg
# ---------------------------------------------------------------------------
DIRETORIO_IMAGENS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "capturas")
os.makedirs(DIRETORIO_IMAGENS, exist_ok=True)  # StaticFiles falha se a pasta não existir

app.mount("/imagens", StaticFiles(directory=DIRETORIO_IMAGENS), name="imagens")


# ---------------------------------------------------------------------------
# Trava de coordenadas: erros de validação na rota de decolagem viram 400
# (o padrão do FastAPI seria 422). Demais rotas mantêm o comportamento padrão.
# ---------------------------------------------------------------------------
ROTA_DECOLAGEM = "/missao/decolar"
MSG_ERRO_COORDENADAS = "As coordenadas devem conter exatamente 8 casas decimais"


@app.exception_handler(RequestValidationError)
async def tratar_erro_validacao(request: Request, exc: RequestValidationError):
    """Converte erros de validação da rota de decolagem em HTTP 400.

    Na rota ``/missao/decolar``, devolve 400 com a mensagem sobre as oito casas
    decimais e a lista dos campos inválidos. Nas demais rotas, mantém o
    tratamento padrão do FastAPI (HTTP 422).

    Args:
        request (fastapi.Request): requisição que falhou na validação.
        exc (fastapi.exceptions.RequestValidationError): erro gerado pelo Pydantic.

    Returns:
        fastapi.responses.JSONResponse: resposta com ``detail`` e
        ``campos_invalidos`` (rota de decolagem) ou a resposta padrão do FastAPI.
    """
    if request.url.path == ROTA_DECOLAGEM:
        campos = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("loc")})
        return JSONResponse(
            status_code=400,
            content={"detail": MSG_ERRO_COORDENADAS, "campos_invalidos": campos},
        )
    return await request_validation_exception_handler(request, exc)

@app.get("/health")
def health():
    """Informa se a API está no ar e em que modo opera.

    Rota ``GET /health``.

    Returns:
        dict: ``{"status": "ok", "drone_mode": DRONE_MODE}``.
    """
    return {"status": "ok", "drone_mode": DRONE_MODE}

@app.post("/testes/voo")
def teste_voo():
    """Executa a rotina de teste de voo: decolar, pairar e pousar.

    Rota ``POST /testes/voo``, usada pela página de Testes. Chama
    :func:`teste_voo_real` ou :func:`teste_voo_mock`, conforme ``DRONE_MODE``.

    Returns:
        dict: ``status`` (``"sucesso"`` ou ``"erro"``) e ``logs`` (list[str]) com
        as etapas executadas.
    """
    if DRONE_MODE == "real":
        return teste_voo_real()
    return teste_voo_mock()

@app.post("/testes/video")
def teste_video():
    """Rota de compatibilidade da página de Testes; não acessa o drone.

    Rota ``POST /testes/video``. A conexão e a ativação da câmera são feitas
    apenas por ``GET /deteccao/stream``, aberto pela tag ``<img>`` da interface,
    para evitar duas conexões com o drone.

    Returns:
        dict: ``{"status": "ok"}``.
    """
    return {"status": "ok"}

@app.post("/testes/voo-video")
def teste_voo_video():
    """Executa a decolagem da rotina de voo com vídeo.

    Rota ``POST /testes/voo-video``. O vídeo é aberto à parte pela rota de stream
    e o pouso é feito por ``POST /emergencia``.

    Returns:
        dict: ``status`` (``"sucesso"`` ou ``"erro"``) e ``logs`` (list[str]).
    """
    if DRONE_MODE == "real":
        return teste_voo_video_real()
    return teste_voo_video_mock()


# ---------------------------------------------------------------------------
# Decolagem da missão com trava de 8 casas decimais nas coordenadas
# ---------------------------------------------------------------------------

# Mesma regex do frontend. re.ASCII faz \d aceitar apenas 0-9 (sem dígitos Unicode).
REGEX_COORDENADA = re.compile(r"^-?\d+\.\d{8}$", re.ASCII)


class CoordenadasDecolagem(BaseModel):
    """Coordenadas do ponto de decolagem, com exatamente oito casas decimais.

    As coordenadas chegam como texto de propósito: um número JSON perde os zeros
    à direita (-23.52223000 vira -23.52223), o que impediria conferir a
    quantidade de casas decimais. Valores numéricos são rejeitados pelo
    Pydantic v2.

    Attributes:
        latitude (str): latitude em graus decimais, por exemplo ``"-23.52223000"``.
        longitude (str): longitude em graus decimais, por exemplo
            ``"-46.67362000"``.
    """
    latitude: str
    longitude: str

    @field_validator("latitude", "longitude")
    @classmethod
    def validar_oito_casas(cls, valor: str) -> str:
        """Confere se a coordenada tem exatamente oito casas decimais.

        Usa a mesma regra da interface: sinal negativo opcional, parte inteira, ponto
        e oito dígitos de 0 a 9 (``REGEX_COORDENADA``).

        Args:
            valor (str): latitude ou longitude recebida.

        Returns:
            str: o próprio valor, se for válido.

        Raises:
            ValueError: se o formato for diferente; na rota de decolagem, o erro vira
                HTTP 400 em :func:`tratar_erro_validacao`.
        """
        if not REGEX_COORDENADA.fullmatch(valor):
            raise ValueError(MSG_ERRO_COORDENADAS)
        return valor


@app.post(ROTA_DECOLAGEM)
def rota_decolar_missao(coords: CoordenadasDecolagem):
    """Decola o drone depois de validar as coordenadas de decolagem.

    Rota ``POST /missao/decolar``. Define as coordenadas como origem da
    odometria, confere a bateria (mínimo de 20 %) e envia o comando de decolagem.

    Args:
        coords (CoordenadasDecolagem): latitude e longitude com oito casas
            decimais.

    Returns:
        dict: ``status``, ``logs`` (list[str]) e ``coordenadas`` (dict com as
        coordenadas recebidas).

    Note:
        Coordenadas inválidas não chegam a esta função: :func:`tratar_erro_validacao`
        devolve HTTP 400. Falhas do drone são devolvidas em ``status="erro"`` e
        nos ``logs``, sem exceção HTTP.

    Example:
        Requisição::

            POST /missao/decolar
            {"latitude": "-23.52223000", "longitude": "-46.67362000"}
    """
    logger.info("Decolagem autorizada em LAT=%s LON=%s", coords.latitude, coords.longitude)
    try:
        definir_origem(float(coords.latitude), float(coords.longitude))
    except Exception as e:
        logger.warning("Falha ao definir origem de decolagem: %s", e)

    resultado = teste_voo_video_real() if DRONE_MODE == "real" else teste_voo_video_mock()
    resultado["logs"].insert(
        0,
        f"[SYS] Coordenadas de decolagem validadas: LAT {coords.latitude} | LON {coords.longitude}",
    )
    resultado["coordenadas"] = {"latitude": coords.latitude, "longitude": coords.longitude}
    return resultado


# ---------------------------------------------------------------------------
# Rota de detecção de resíduos com stream MJPEG em tempo real
# ---------------------------------------------------------------------------

@app.get("/deteccao/stream")
def deteccao_stream(ia: bool = True):
    """Transmite o vídeo do drone em MJPEG, com ou sem detecção.

    Rota ``GET /deteccao/stream``, aberta pela tag ``<img>`` da página de
    Detecção e pelo monitor da página de Testes.

    Args:
        ia (bool, optional): parâmetro de consulta; ``?ia=false`` transmite o
            vídeo sem inferência. Padrão: True.

    Returns:
        fastapi.responses.StreamingResponse: fluxo ``multipart/x-mixed-replace``
        gerado por :func:`deteccao_stream.gerar_stream_deteccao`.
    """
    logger.info(f"Iniciando stream de vídeo (IA ativada: {ia})...")
    return StreamingResponse(
        gerar_stream_deteccao(drone_global, usar_ia=ia),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


# ---------------------------------------------------------------------------
# Schema Pydantic e rotas de persistência (Voo + Detecção + Recorrência)
# ---------------------------------------------------------------------------

class DeteccaoCreate(BaseModel):
    """Dados de uma detecção enviados pelo cliente (esquema Pydantic).

    Não é usado pelas rotas atuais, que obtêm esses valores do estado do stream
    (:func:`deteccao_stream.obter_captura`).

    Attributes:
        lat (float): latitude, em graus decimais.
        lon (float): longitude, em graus decimais.
        confianca (float): confiança da detecção, de 0 a 1.
        img_path (str): caminho relativo da imagem.
    """
    lat: float
    lon: float
    confianca: float
    img_path: str


@app.post("/voo/iniciar")
def rota_iniciar_voo(db: Session = Depends(get_db)):
    """Cria um registro de voo com a data do dia.

    Rota ``POST /voo/iniciar``.

    Args:
        db (sqlalchemy.orm.Session): sessão fornecida por :func:`database.get_db`.

    Returns:
        dict: ``id_voo`` (int) e ``data_voo`` (str no formato AAAA-MM-DD).
    """
    voo = crud.iniciar_voo(db)
    return {"id_voo": voo.id_voo, "data_voo": str(voo.data_voo)}


@app.post("/deteccao/registrar/{id_voo}")
def rota_registrar_deteccao(
    id_voo: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Registra uma infração a partir do quadro atual do vídeo.

    Rota ``POST /deteccao/registrar/{id_voo}``, acionada pelo botão de captura da
    página de Detecção. Usa o último quadro anotado (com até 3 s), a posição
    estimada e a maior confiança da última inferência; grava a imagem em
    ``capturas/`` e a linha em ``deteccao``, e agenda a verificação de
    recorrência em segundo plano.

    Args:
        id_voo (int): voo ao qual a infração pertence; precisa existir na tabela
            ``voo``.
        background_tasks (fastapi.BackgroundTasks): tarefas executadas depois da
            resposta.
        db (sqlalchemy.orm.Session): sessão fornecida por :func:`database.get_db`.

    Returns:
        dict: ``status``, ``id_deteccao``, ``latitude``, ``longitude``,
        ``confianca_ia`` e ``caminho_imagem``.

    Raises:
        sqlalchemy.exc.IntegrityError: se ``id_voo`` não existir (o FastAPI
            responde HTTP 500).

    Note:
        Se não houver quadro recente (stream fechado ou IA desativada), a rota
        grava uma imagem preta com as coordenadas fixas -23.52223000,
        -46.67362000 e confiança 0,85. Esse comportamento serve a testes e deve
        ser bloqueado antes de uso real (seção 6.2 do TCC).
    """
    captura = obter_captura()

    if captura is not None:
        frame = captura["frame"]
        lat = float(captura["lat"])
        lon = float(captura["lon"])
        confianca = float(captura["confianca"])
    else:
        # Fallback seguro caso o stream ainda não tenha gerado frames ou esteja em teste
        import numpy as np
        frame = np.zeros((480, 640, 3), dtype=np.uint8)
        lat = -23.52223000
        lon = -46.67362000
        confianca = 0.85

    nome_img = f"drone_frame_{int(time.time() * 1000)}.jpg"
    caminho_completo = os.path.join(DIRETORIO_IMAGENS, nome_img)
    cv2.imwrite(caminho_completo, frame)
    caminho_relativo = f"capturas/{nome_img}"

    id_deteccao = crud.salvar_deteccao(
        db, id_voo, lat, lon, confianca, caminho_relativo
    )

    background_tasks.add_task(
        crud.verificar_recorrencia_assincrona,
        db, id_deteccao, lat, lon,
    )

    return {
        "status": "sucesso",
        "id_deteccao": id_deteccao,
        "latitude": lat,
        "longitude": lon,
        "confianca_ia": confianca,
        "caminho_imagem": caminho_relativo,
    }
 
 
@app.get("/deteccao/listar")
def listar_deteccoes(db: Session = Depends(get_db)):
    """Lista todas as detecções gravadas, da mais recente para a mais antiga.

    Rota ``GET /deteccao/listar``, usada pelo Dashboard (tabela e mapa).

    Args:
        db (sqlalchemy.orm.Session): sessão fornecida por :func:`database.get_db`.

    Returns:
        list[dict] | dict: lista com ``id_deteccao``, ``id_voo``, ``latitude``,
        ``longitude``, ``confianca_ia`` e ``caminho_imagem`` de cada detecção; em
        caso de erro, ``{"status": "erro", "detalhe": <mensagem>}``, com HTTP 200.

    Note:
        A rota não exige autenticação (caso de teste CT13).
    """
    try:
        registros = db.query(Deteccao).order_by(Deteccao.id_deteccao.desc()).all()
        # Extrai os dados do SQLAlchemy e converte em dicionários JSON-friendly
        resultado = [
            {
                "id_deteccao": reg.id_deteccao,
                "id_voo": reg.id_voo,
                "latitude": float(reg.latitude),
                "longitude": float(reg.longitude),
                "confianca_ia": float(reg.confianca_ia),
                "caminho_imagem": reg.caminho_imagem
            }
            for reg in registros
        ]
        return resultado
    except Exception as e:
        return {"status": "erro", "detalhe": str(e)}

def teste_voo_mock():
    """Simula a rotina de teste de voo, sem acessar o drone.

    Returns:
        dict: ``status="sucesso"`` e ``logs`` (list[str]) com as etapas simuladas.
    """
    logs = []
    logs.append("[SYS] Conectando ao drone (simulado)...")
    logs.append("[SYS] Bateria: 85%")
    logs.append("[SYS] Decolando...")
    time.sleep(1)
    logs.append("[SYS] Voo estabilizado.")
    logs.append("[SYS] Pousando...")
    logs.append("[SYS] Pouso concluído com sucesso.")
    return {"status": "sucesso", "logs": logs}

def teste_video_mock():
    """Simula a rotina de teste de vídeo, sem acessar o drone.

    Não é chamada pelas rotas atuais.

    Returns:
        dict: ``status="sucesso"`` e ``logs`` (list[str]) com as etapas simuladas.
    """
    logs = []
    logs.append("[SYS] Conectando ao drone (simulado)...")
    logs.append("[VID] Ativando stream de vídeo...")
    time.sleep(1)
    logs.append("[VID] Stream recebido com sucesso.")
    logs.append("[SYS] Encerrando stream.")
    return {"status": "sucesso", "logs": logs}

def teste_voo_video_mock():
    """Simula a decolagem da rotina de voo com vídeo, sem acessar o drone.

    Returns:
        dict: ``status="sucesso"`` e ``logs`` (list[str]) com as etapas simuladas.
    """
    logs = []
    logs.append("[SYS] Conectando ao drone (simulado)...")
    logs.append("[VID] Ativando stream de vídeo...")
    logs.append("[SYS] Decolando...")
    time.sleep(1)
    logs.append("[SYS] Voo estabilizado, vídeo ativo em paralelo.")
    logs.append("[SYS] Pousando...")
    logs.append("[SYS] Pouso concluído com sucesso.")
    return {"status": "sucesso", "logs": logs}


def teste_voo_real():
    """Executa no drone o teste de voo: conectar, decolar, pairar 5 s e pousar.

    Usa a instância global do drone e não chama ``tello.end()``: no djitellopy,
    ``end()`` remove o endereço 192.168.10.1 do registro interno e quebra o
    stream e o heartbeat em execução (``KeyError: '192.168.10.1'``).

    Returns:
        dict: ``status`` (``"sucesso"`` ou ``"erro"``) e ``logs`` (list[str]).
        Com bateria abaixo de 20 %, a decolagem é cancelada e ``status`` é
        ``"erro"``.

    Note:
        Exceções do drone são capturadas e devolvidas em ``logs`` com o prefixo
        ``[ERRO]``.
    """
    logs = []
    tello = drone_global
    try:
        logs.append("[SYS] Conectando ao drone...")
        tello.connect()  # mesmo objeto/socket do Singleton: não abre nova porta UDP

        bateria = tello.get_battery()
        logs.append(f"[SYS] Bateria: {bateria}%")

        if bateria < 20:
            logs.append("[SYS] Bateria abaixo de 20%. Abortando decolagem.")
            return {"status": "erro", "logs": logs}

        logs.append("[SYS] Decolando...")
        tello.takeoff()

        time.sleep(5)
        logs.append("[SYS] Voo estabilizado.")

        logs.append("[SYS] Pousando...")
        tello.land()
        logs.append("[SYS] Pouso concluído com sucesso.")

        return {"status": "sucesso", "logs": logs}

    except Exception as e:
        logs.append(f"[ERRO] {e}")
        return {"status": "erro", "logs": logs}

def teste_voo_video_real():
    """Envia apenas a decolagem, usando a instância global do drone.

    A conexão e a câmera ficam a cargo de ``GET /deteccao/stream``, aberto pela
    tag ``<img>`` da interface, e o pouso, de ``POST /emergencia``.

    Returns:
        dict: ``status`` (``"sucesso"`` ou ``"erro"``) e ``logs`` (list[str]).
        Com bateria abaixo de 20 %, a decolagem é cancelada.

    Note:
        Exceções do drone são capturadas e devolvidas em ``logs`` com o prefixo
        ``[ERRO]``.
    """
    logs = []
    try:
        bateria = drone_global.get_battery()
        logs.append(f"[SYS] Bateria: {bateria}%")

        if bateria < 20:
            logs.append("[SYS] Bateria abaixo de 20%. Abortando decolagem.")
            return {"status": "erro", "logs": logs}

        logs.append("[SYS] Decolando...")
        drone_global.takeoff()
        logs.append("[SYS] Decolagem realizada com sucesso.")

        return {"status": "sucesso", "logs": logs}

    except Exception as e:
        logs.append(f"[ERRO] {e}")
        return {"status": "erro", "logs": logs}


# ---------------------------------------------------------------------------
# Rota de emergência — pouso imediato
# ---------------------------------------------------------------------------

@app.post("/emergencia")
def emergencia():
    """Pousa o drone imediatamente.

    Rota ``POST /emergencia``, ligada ao botão de pouso da interface. Se o drone
    já estiver no solo, apenas informa isso nos logs.

    Returns:
        dict: ``status`` (``"sucesso"`` ou ``"erro"``) e ``logs`` (list[str]).
    """
    logs = []
    try:
        if drone_global.is_flying:
            logs.append("[SYS] Drone em voo — enviando comando de pouso...")
            drone_global.land()
            logs.append("[SYS] Pouso realizado com sucesso.")
        else:
            logs.append("[SYS] Drone já está no solo.")

        return {"status": "sucesso", "logs": logs}

    except Exception as e:
        logger.exception("Erro ao pousar o drone.")
        logs.append(f"[ERRO] {e}")
        return {"status": "erro", "logs": logs}


# ---------------------------------------------------------------------------
# Modelo e rota de controle manual (RC) via teclado
# ---------------------------------------------------------------------------

class ControleRC(BaseModel):
    """Comando de controle remoto enviado pela interface a cada tecla.

    Cada valor vai de -100 a 100 (porcentagem da velocidade máxima), como no
    comando ``rc`` do SDK do Tello; o djitellopy limita valores fora dessa faixa.

    Attributes:
        lr (int): esquerda (negativo) ou direita (positivo).
        fb (int): trás (negativo) ou frente (positivo).
        ud (int): descer (negativo) ou subir (positivo).
        yv (int): giro anti-horário (negativo) ou horário (positivo).
    """
    lr: int  # left/right
    fb: int  # forward/backward
    ud: int  # up/down
    yv: int  # yaw velocity


@app.post("/controle")
def controle_rc(cmd: ControleRC):
    """Envia um comando de controle remoto ao drone.

    Rota ``POST /controle``, chamada pela página de Detecção ao pressionar
    W/S/A/D, I/K ou J/L.

    Args:
        cmd (ControleRC): velocidades nos quatro eixos.

    Returns:
        dict: ``{"status": "ok"}`` ou ``{"status": "erro", "erro": <mensagem>}``.

    Example:
        Requisição para avançar a 50 %::

            POST /controle
            {"lr": 0, "fb": 50, "ud": 0, "yv": 0}
    """
    try:
        drone_global.send_rc_control(cmd.lr, cmd.fb, cmd.ud, cmd.yv)
        return {"status": "ok"}
    except Exception as e:
        logger.exception("Erro ao enviar controle RC.")
        return {"status": "erro", "erro": str(e)}