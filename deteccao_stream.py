"""Detecção de resíduos em tempo real com YOLOv8 e DJI Tello.

Gera o vídeo MJPEG anotado consumido pela página de Detecção e mantém o estado
usado pela rota de registro de infrações. O processamento usa três threads e
um laço principal:

* Thread 1 (heartbeat): envia ``send_rc_control(0, 0, 0, 0)`` a cada 1,5 s
  para que o Tello não pouse sozinho após cerca de 15 s sem comandos.
* Thread 2 (vídeo): ``djitellopy.BackgroundFrameRead``, que decodifica o
  H.264 da porta UDP 11111 com PyAV.
* Thread 3 (inferência): executa o YOLOv8 sobre o quadro mais recente, na GPU
  quando disponível, sem travar o vídeo.
* Laço principal: desenha as caixas e a telemetria, estima a posição por
  odometria e codifica cada quadro em JPEG.

Attributes:
    _CONF_THRESHOLD (float): limiar de confiança das detecções (0,60).
    _INFER_IMGSZ (int): lado maior da imagem de inferência, em pixels (320).
    _METROS_PARA_GRAUS (float): fator de conversão de metros para graus
        (0,000009 grau por metro).
    _MAX_FALHAS_GPU (int): falhas seguidas na GPU antes de passar para a CPU (5).
    _CAPTURA_MAX_IDADE_S (float): idade máxima, em segundos, do quadro aceito
        no registro de infração (3,0).
"""

import logging
import os
import time
import threading
from pathlib import Path
from typing import Generator

import cv2
import torch
from djitellopy import Tello
from ultralytics import YOLO

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
_MODEL_PATH = Path(__file__).parent / "models" / "best.pt"
_CONF_THRESHOLD = 0.60
_INFER_IMGSZ = 320  # Resolução otimizada para velocidade

_INIT_LAT = -23.522230
_INIT_LON = -46.673620
_METROS_PARA_GRAUS = 0.000009

_HUD_COLOR = (0, 255, 0)
_HUD_FONT = cv2.FONT_HERSHEY_SIMPLEX
_HUD_SCALE = 0.55
_HUD_THICKNESS = 1

# ---------------------------------------------------------------------------
# Variável Global de Estado da IA (Thread 3)
# ---------------------------------------------------------------------------
_estado_ia = {
    "frame_recente": None,
    "resultado": None,
    "lock": threading.Lock(),
    "evento_novo_frame": threading.Event(),
}

# Intervalo do watchdog que verifica se a Thread 3 (YOLO) continua viva
_WATCHDOG_INTERVALO_S = 2.0
# Falhas consecutivas na GPU antes de cair para CPU
_MAX_FALHAS_GPU = 5
# Idade máxima (s) de um frame para ser aceito pela captura de infração
_CAPTURA_MAX_IDADE_S = 3.0

# ---------------------------------------------------------------------------
# Estado compartilhado para captura de infração (lido pela rota do FastAPI)
# ---------------------------------------------------------------------------
_estado_captura = {
    "frame": None,          # último frame BGR já anotado (boxes + HUD)
    "confianca": 0.0,       # maior confiança da última inferência
    "lat": _INIT_LAT,
    "lon": _INIT_LON,
    "timestamp": 0.0,
    "origem_pendente": None,  # (lat, lon) definida na decolagem
    "lock": threading.Lock(),
}


def definir_origem(lat: float, lon: float) -> None:
    """Define as coordenadas de decolagem como origem da odometria.

    Chamada pela rota ``POST /missao/decolar``. A nova origem é aplicada pelo laço
    principal do stream no próximo quadro processado.

    Args:
        lat (float): latitude do ponto de decolagem, em graus decimais.
        lon (float): longitude do ponto de decolagem, em graus decimais.

    Returns:
        None

    Example:
        >>> definir_origem(-23.52223000, -46.67362000)
    """
    with _estado_captura["lock"]:
        _estado_captura["origem_pendente"] = (lat, lon)
        _estado_captura["lat"], _estado_captura["lon"] = lat, lon
    logger.info("Origem de navegação definida: LAT=%.8f LON=%.8f", lat, lon)


def obter_captura() -> dict | None:
    """Devolve uma cópia do estado atual para o registro de uma infração.

    Returns:
        dict | None: dicionário com as chaves ``frame`` (numpy.ndarray BGR já
        anotado), ``confianca`` (float, maior confiança da última inferência),
        ``lat`` e ``lon`` (float, posição estimada). Devolve ``None`` se não houver
        quadro ou se o último quadro tiver mais de ``_CAPTURA_MAX_IDADE_S``
        segundos.

    Note:
        O estado só é publicado quando o stream roda com a IA ativada
        (``usar_ia=True``).
    """
    with _estado_captura["lock"]:
        frame = _estado_captura["frame"]
        if frame is None or time.time() - _estado_captura["timestamp"] > _CAPTURA_MAX_IDADE_S:
            return None
        return {
            "frame": frame.copy(),
            "confianca": _estado_captura["confianca"],
            "lat": _estado_captura["lat"],
            "lon": _estado_captura["lon"],
        }


# ---------------------------------------------------------------------------
# Funções Auxiliares
# ---------------------------------------------------------------------------
def _carregar_modelo(caminho: Path | str | None = None) -> YOLO:
    """Carrega os pesos do YOLOv8 usados na inferência.

    Args:
        caminho (pathlib.Path | str | None, optional): arquivo de pesos. Se
            omitido, usa a variável de ambiente ``YOLO_MODEL_PATH`` ou, na falta
            dela, ``models/best.pt``.

    Returns:
        ultralytics.YOLO: modelo carregado.

    Raises:
        FileNotFoundError: se o arquivo de pesos não existir.
    """
    caminho = Path(caminho or os.getenv("YOLO_MODEL_PATH", str(_MODEL_PATH)))
    if not caminho.exists():
        raise FileNotFoundError(f"Modelo YOLO não encontrado em '{caminho}'.")
    logger.info("Carregando modelo YOLO de '%s'...", caminho)
    return YOLO(str(caminho))


def _desenhar_hud(frame, bateria: int, velocidade: float, lat: float, lon: float) -> None:
    """Escreve a telemetria no canto superior esquerdo do quadro (HUD).

    O quadro é alterado no próprio array. O texto recebe uma sombra preta para
    continuar legível sobre fundos claros.

    Args:
        frame (numpy.ndarray): quadro BGR a ser anotado.
        bateria (int): carga da bateria, em %.
        velocidade (float): velocidade horizontal informada pelo drone, exibida
            como cm/s (a unidade é discutida na seção 3.6.3 do TCC).
        lat (float): latitude estimada, em graus decimais.
        lon (float): longitude estimada, em graus decimais.

    Returns:
        None
    """
    linhas = [
        f"BAT: {bateria}%",
        f"VEL: {velocidade:.1f} cm/s",
        f"LAT: {lat:.6f}",
        f"LON: {lon:.6f}",
    ]
    y0 = 25
    for i, texto in enumerate(linhas):
        y = y0 + i * 22
        cv2.putText(frame, texto, (11, y + 1), _HUD_FONT, _HUD_SCALE, (0, 0, 0), _HUD_THICKNESS + 1)
        cv2.putText(frame, texto, (10, y), _HUD_FONT, _HUD_SCALE, _HUD_COLOR, _HUD_THICKNESS)


def _frame_para_jpeg(frame) -> bytes:
    """Codifica um quadro em JPEG com qualidade 80.

    Args:
        frame (numpy.ndarray): quadro BGR.

    Returns:
        bytes: imagem JPEG codificada.

    Raises:
        RuntimeError: se o OpenCV não conseguir codificar o quadro.
    """
    sucesso, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not sucesso:
        raise RuntimeError("Falha ao codificar frame em JPEG.")
    return buffer.tobytes()


# ---------------------------------------------------------------------------
# Thread 1: Heartbeat Anti-Queda Isolado
# ---------------------------------------------------------------------------
def _thread_heartbeat_anti_queda(tello: Tello, stop_event: threading.Event) -> None:
    """Mantém o drone no ar com um comando neutro a cada 1,5 s (Thread 1).

    O firmware do Tello pousa automaticamente após cerca de 15 s sem receber
    comandos. Esta função roda em uma thread daemon, separada do vídeo e da
    inferência; falhas pontuais de envio são registradas no log sem interromper
    o laço.

    Args:
        tello (djitellopy.Tello): instância compartilhada do drone.
        stop_event (threading.Event): sinal de parada; quando acionado, a thread
            termina em até 1,5 s.

    Returns:
        None
    """
    logger.info("Thread 1 (Heartbeat Anti-Queda) iniciada.")
    while not stop_event.is_set():
        try:
            tello.send_rc_control(0, 0, 0, 0)
        except Exception as e:
            logger.warning("Falha temporária no heartbeat do drone: %s", e)
        # Aguarda 1.5 segundos ou desperta imediatamente ao receber stop_event
        stop_event.wait(1.5)
    logger.info("Thread 1 (Heartbeat Anti-Queda) finalizada.")


# ---------------------------------------------------------------------------
# Thread 3: YOLO Assíncrono
# ---------------------------------------------------------------------------
def _maior_confianca(resultado) -> float:
    """Devolve a maior confiança entre as caixas de um resultado do YOLO.

    Args:
        resultado (ultralytics.engine.results.Results | None): resultado de uma
            inferência.

    Returns:
        float: maior confiança, de 0 a 1, ou 0.0 se não houver caixas ou se o
        resultado for inválido.
    """
    try:
        boxes = getattr(resultado, "boxes", None)
        if boxes is None or len(boxes) == 0:
            return 0.0
        return float(boxes.conf.max().item())
    except Exception:
        return 0.0


def _thread_ia_yolo(modelo: YOLO, stop_event: threading.Event) -> None:
    """Executa a inferência do YOLOv8 em paralelo ao vídeo (Thread 3).

    Consome sempre o quadro mais recente publicado pelo laço principal, sem fila,
    e grava o resultado em ``_estado_ia``. Assim o vídeo segue no ritmo da câmera
    e as caixas exibidas correspondem à última inferência concluída.

    Args:
        modelo (ultralytics.YOLO): modelo carregado por :func:`_carregar_modelo`.
        stop_event (threading.Event): sinal de parada da thread.

    Returns:
        None

    Raises:
        BaseException: um erro fora do laço é registrado como CRITICAL e
            propagado; o watchdog do laço principal reinicia a thread.

    Note:
        Um erro em um quadro é registrado e o quadro é descartado, sem encerrar a
        thread. Depois de ``_MAX_FALHAS_GPU`` falhas seguidas na GPU, a inferência
        passa para a CPU. O evento de novo quadro é limpo a cada volta e a espera
        tem tempo limite de 0,05 s, para que um sinal perdido não deixe a thread
        parada.
    """
    logger.info("Thread 3 (YOLO Assíncrono) iniciada.")
    evento = _estado_ia["evento_novo_frame"]
    lock = _estado_ia["lock"]

    try:
        device = "0" if torch.cuda.is_available() else "cpu"
    except Exception as e:
        logger.warning("Falha ao consultar CUDA (%s). Usando CPU.", e)
        device = "cpu"
    logger.info("Dispositivo de inferência YOLO: %s", device)

    falhas_consecutivas = 0

    try:
        while not stop_event.is_set():
            try:
                # Aguarda novo frame (ou timeout) e limpa o evento SEMPRE, antes de consumir
                # o frame. Assim, um frame publicado durante a inferência re-sinaliza o evento.
                evento.wait(timeout=0.05)
                evento.clear()

                with lock:
                    frame_copia = _estado_ia["frame_recente"]
                    _estado_ia["frame_recente"] = None

                if frame_copia is None:
                    continue

                resultados = modelo.predict(
                    source=frame_copia,
                    conf=_CONF_THRESHOLD,
                    imgsz=_INFER_IMGSZ,
                    device=device,
                    verbose=False,
                )
                if resultados:
                    with lock:
                        _estado_ia["resultado"] = resultados[0]

                falhas_consecutivas = 0

            except Exception:
                falhas_consecutivas += 1
                logger.exception(
                    "Erro na Thread 3 (YOLO) — falha consecutiva #%d. Frame descartado, thread continua viva.",
                    falhas_consecutivas,
                )

                if device != "cpu" and falhas_consecutivas >= _MAX_FALHAS_GPU:
                    logger.error(
                        "%d falhas seguidas na GPU. Alternando inferência YOLO para CPU.",
                        falhas_consecutivas,
                    )
                    device = "cpu"
                    falhas_consecutivas = 0
                    try:
                        torch.cuda.empty_cache()
                    except Exception:
                        pass

                # Backoff curto para não inundar o log nem fritar a CPU em erro repetitivo
                stop_event.wait(min(0.1 * falhas_consecutivas, 2.0))
    except BaseException:
        # Última linha de defesa: nunca morrer sem deixar rastro no log.
        logger.critical("Thread 3 (YOLO) encerrada por erro inesperado fora do loop.", exc_info=True)
        raise
    finally:
        logger.info("Thread 3 (YOLO Assíncrono) finalizada.")


def _iniciar_thread_ia(modelo: YOLO, stop_event: threading.Event) -> threading.Thread:
    """Cria e inicia a thread de inferência (Thread 3).

    Usada na abertura do stream e pelo watchdog, quando a thread anterior deixa
    de estar ativa.

    Args:
        modelo (ultralytics.YOLO): modelo carregado.
        stop_event (threading.Event): sinal de parada compartilhado com as demais
            threads.

    Returns:
        threading.Thread: thread daemon já iniciada, com o nome
        ``Thread-YOLO-Inferencia``.
    """
    thread = threading.Thread(
        target=_thread_ia_yolo,
        args=(modelo, stop_event),
        daemon=True,
        name="Thread-YOLO-Inferencia",
    )
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# Gerador Principal MJPEG (Thread 2 + Pipeline de Streaming)
# ---------------------------------------------------------------------------
def gerar_stream_deteccao(tello: Tello, modelo_path: str | None = None, usar_ia: bool = True) -> Generator[bytes, None, None]:
    """Gera o vídeo MJPEG anotado com as detecções e a telemetria.

    Conecta ao drone, liga a câmera e inicia as threads de heartbeat, de vídeo e,
    se ``usar_ia`` for verdadeiro, de inferência. A cada quadro, desenha as caixas
    da última inferência, atualiza a posição por odometria (Equações 10 e 11 do
    TCC), escreve a telemetria e entrega o quadro em JPEG. O ritmo é o da câmera,
    sem pausas artificiais.

    Args:
        tello (djitellopy.Tello): instância compartilhada do drone (Singleton de
            main.py).
        modelo_path (str | None, optional): arquivo de pesos; se omitido, segue a
            regra de :func:`_carregar_modelo`.
        usar_ia (bool, optional): se falso, transmite o vídeo sem inferência e sem
            publicar o estado de captura. Padrão: True.

    Yields:
        bytes: uma parte ``multipart/x-mixed-replace`` com o cabeçalho
        ``Content-Type: image/jpeg`` e o quadro JPEG.

    Raises:
        FileNotFoundError: se ``usar_ia`` for verdadeiro e o arquivo de pesos não
            existir (na primeira iteração, antes da conexão com o drone).

    Note:
        Com bateria abaixo de 10 % na abertura, o gerador termina sem transmitir.
        Ao terminar, por desconexão do navegador ou por erro, as threads são
        paradas, a câmera é desligada (``streamoff``) e o estado global é limpo.
        Um erro em um quadro descarta só aquele quadro.

    Example:
        >>> StreamingResponse(
        ...     gerar_stream_deteccao(drone_global, usar_ia=True),
        ...     media_type="multipart/x-mixed-replace; boundary=frame")
    """
    modelo = _carregar_modelo(modelo_path) if usar_ia else None
    stop_event = threading.Event()

    thread_heartbeat = None
    thread_ia = None
    frame_reader = None

    try:
        # Conexão inicial e verificação de integridade
        logger.info("Verificando conexão com o DJI Tello...")
        try:
            tello.connect()
        except Exception as e:
            logger.warning("Aviso na conexão com o Tello (pode já estar conectado): %s", e)

        try:
            bateria = tello.get_battery()
            logger.info("Conectado ao Tello. Bateria: %s%%", bateria)
            if bateria is not None and bateria < 10:
                logger.warning("Bateria crítica (%d%%). Abortando inicialização do stream.", bateria)
                return
        except Exception as e:
            logger.warning("Não foi possível obter a bateria inicial: %s", e)

        # Ativação do stream nativo de vídeo
        logger.info("Ativando stream de vídeo nativo...")
        tello.streamon()
        time.sleep(1.0)  # Breve estabilização do hardware da câmera do drone

        # -----------------------------------------------------------------------
        # 1. Inicialização da Thread 1: Heartbeat Anti-Queda Isolado
        # -----------------------------------------------------------------------
        thread_heartbeat = threading.Thread(
            target=_thread_heartbeat_anti_queda,
            args=(tello, stop_event),
            daemon=True,
            name="Thread-Heartbeat-Tello",
        )
        thread_heartbeat.start()

        # -----------------------------------------------------------------------
        # 2. Inicialização da Thread 2: Gerenciador de Vídeo Nativo (PyAV)
        # -----------------------------------------------------------------------
        frame_reader = tello.get_frame_read()

        # -----------------------------------------------------------------------
        # 3. Inicialização da Thread 3: YOLO Assíncrono (Opcional)
        # -----------------------------------------------------------------------
        if usar_ia:
            thread_ia = _iniciar_thread_ia(modelo, stop_event)

        logger.info("Stream e threads ativas. Iniciando transmissão MJPEG...")

        with _estado_captura["lock"]:
            lat, lon = _estado_captura["lat"], _estado_captura["lon"]
            _estado_captura["origem_pendente"] = None
        t_anterior = time.time()
        t_ultimo_watchdog = t_anterior

        # -----------------------------------------------------------------------
        # Loop Principal: Gerador MJPEG sem sleeps artificiais
        # -----------------------------------------------------------------------
        while True:
            # Watchdog: se a Thread 3 (YOLO) morrer, loga e reinicia em vez de congelar a IA
            agora = time.time()
            if usar_ia and agora - t_ultimo_watchdog >= _WATCHDOG_INTERVALO_S:
                t_ultimo_watchdog = agora
                if not stop_event.is_set() and (thread_ia is None or not thread_ia.is_alive()):
                    logger.error("Watchdog: Thread 3 (YOLO) não está viva. Reiniciando...")
                    thread_ia = _iniciar_thread_ia(modelo, stop_event)

            try:
                frame = frame_reader.frame
            except Exception as e:
                logger.debug("Falha na captura do frame PyAV: %s", e)
                time.sleep(0.01)
                continue

            # Se o frame falhar ou o buffer PyAV ainda estiver vazio, aguarda brevemente sem estourar exceção
            if frame is None or frame.size == 0 or not frame.any():
                time.sleep(0.01)
                continue

            try:
                # O djitellopy/PyAV decodifica em RGB; convertemos para BGR para uso no OpenCV e YOLO
                frame_bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)

                frame_anotado = frame_bgr
                resultado_atual = None

                if usar_ia:
                    # Thread 3 (YOLO): envia o frame recente e busca o resultado mais recente
                    with _estado_ia["lock"]:
                        _estado_ia["frame_recente"] = frame_bgr.copy()
                        resultado_atual = _estado_ia["resultado"]
                    _estado_ia["evento_novo_frame"].set()

                    # Renderização das bounding boxes se houver inferência concluída.
                    # Falha no plot não derruba o stream: segue com o frame cru.
                    if resultado_atual is not None:
                        try:
                            frame_anotado = resultado_atual.plot(img=frame_bgr)
                        except Exception as e:
                            logger.warning("Falha ao desenhar detecções no frame: %s", e)

                # Telemetria local não-bloqueante (leitura de estado em memória do Tello)
                try:
                    bat_val = tello.get_battery()
                    bateria = bat_val if isinstance(bat_val, int) else 0
                    vx_val = tello.get_speed_x()
                    speed_x = vx_val if isinstance(vx_val, (int, float)) else 0
                    vy_val = tello.get_speed_y()
                    speed_y = vy_val if isinstance(vy_val, (int, float)) else 0
                except Exception:
                    bateria = 0
                    speed_x, speed_y = 0, 0

                velocidade = (speed_x**2 + speed_y**2) ** 0.5

                t_agora = time.time()
                delta_t = t_agora - t_anterior
                t_anterior = t_agora

                # Origem redefinida na decolagem (POST /missao/decolar)
                with _estado_captura["lock"]:
                    origem = _estado_captura["origem_pendente"]
                    _estado_captura["origem_pendente"] = None
                if origem is not None:
                    lat, lon = origem

                lat += ((speed_x * delta_t) / 100.0) * _METROS_PARA_GRAUS
                lon += ((speed_y * delta_t) / 100.0) * _METROS_PARA_GRAUS

                _desenhar_hud(frame_anotado, bateria, velocidade, lat, lon)

                # Publica o estado para a rota de captura de infração (se IA ativada)
                if usar_ia:
                    with _estado_captura["lock"]:
                        _estado_captura["frame"] = frame_anotado
                        _estado_captura["confianca"] = _maior_confianca(resultado_atual)
                        _estado_captura["lat"], _estado_captura["lon"] = lat, lon
                        _estado_captura["timestamp"] = t_agora

                # Codificação JPEG
                jpeg_bytes = _frame_para_jpeg(frame_anotado)
            except Exception:
                # Um frame problemático não pode encerrar o stream (o navegador congelaria no último frame)
                logger.exception("Erro ao processar frame do stream. Frame descartado.")
                time.sleep(0.01)
                continue

            # Envio do multipart MJPEG (fora do try: GeneratorExit precisa propagar normalmente)
            yield (b"--frame\r\n" b"Content-Type: image/jpeg\r\n\r\n" + jpeg_bytes + b"\r\n")

    except GeneratorExit:
        logger.info("Cliente desconectou do stream MJPEG.")
    except Exception as e:
        logger.exception("Exceção inesperada no loop do stream: %s", e)
    finally:
        logger.info("Iniciando limpeza e encerramento seguro dos recursos do stream...")

        # 1. Sinaliza parada para todas as threads
        stop_event.set()
        if usar_ia:
            _estado_ia["evento_novo_frame"].set()

        # 2. Aguarda a finalização das threads de suporte
        if thread_heartbeat is not None and thread_heartbeat.is_alive():
            thread_heartbeat.join(timeout=2.0)
        if thread_ia is not None and thread_ia.is_alive():
            thread_ia.join(timeout=2.0)

        # 3. Encerra o worker de decodificação de frames PyAV
        if frame_reader is not None:
            try:
                frame_reader.stop()
            except Exception as e:
                logger.debug("Erro ao parar frame_reader: %s", e)

        # 4. Desliga o stream de vídeo no Tello (libera a porta UDP 11111)
        try:
            tello.streamoff()
            logger.info("Stream de vídeo desativado (tello.streamoff com sucesso).")
        except Exception as e:
            logger.warning("Falha ao desligar o stream no Tello: %s", e)

        # 5. Reseta a variável global de estado da IA
        if usar_ia:
            with _estado_ia["lock"]:
                _estado_ia["frame_recente"] = None
                _estado_ia["resultado"] = None
            with _estado_captura["lock"]:
                _estado_captura["frame"] = None
                _estado_captura["confianca"] = 0.0

        logger.info("Recursos liberados e gerador de stream finalizado.")