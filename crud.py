"""Operações de persistência e consulta espacial (PostgreSQL com PostGIS).

Reúne as funções chamadas pelas rotas de main.py para criar voos, gravar
detecções e registrar recorrências por proximidade geográfica. Todas recebem
uma sessão aberta por :func:`database.get_db` e fazem ``commit`` ao final.
"""

import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from models import Voo, Deteccao, Recorrencia


# ---------------------------------------------------------------------------
# 1. Iniciar um novo voo
# ---------------------------------------------------------------------------

def iniciar_voo(db: Session) -> Voo:
    """Cria um registro de voo com a data do dia.

    Args:
        db (sqlalchemy.orm.Session): sessão ativa do banco.

    Returns:
        models.Voo: voo gravado, com ``id_voo`` preenchido.

    Raises:
        sqlalchemy.exc.SQLAlchemyError: se a inserção ou o commit falharem.

    Example:
        >>> voo = iniciar_voo(db)
        >>> voo.id_voo
        3
    """
    novo_voo = Voo(data_voo=datetime.date.today())
    db.add(novo_voo)
    db.commit()
    db.refresh(novo_voo)
    return novo_voo


# ---------------------------------------------------------------------------
# 2. Salvar uma detecção
# ---------------------------------------------------------------------------

def salvar_deteccao(
    db: Session,
    id_voo: int,
    lat: float,
    lon: float,
    confianca: float,
    img_path: str,
) -> int:
    """Grava uma detecção e devolve o seu identificador.

    Args:
        db (sqlalchemy.orm.Session): sessão ativa do banco.
        id_voo (int): voo ao qual a detecção pertence; precisa existir na tabela
            ``voo``.
        lat (float): latitude estimada, em graus decimais.
        lon (float): longitude estimada, em graus decimais.
        confianca (float): confiança da detecção, de 0 a 1; a coluna
            ``NUMERIC(3, 2)`` guarda duas casas decimais.
        img_path (str): caminho relativo da imagem de evidência, com no máximo
            255 caracteres.

    Returns:
        int: ``id_deteccao`` gerado pelo banco.

    Raises:
        sqlalchemy.exc.IntegrityError: se ``id_voo`` não existir (violação da
            chave estrangeira).
        sqlalchemy.exc.SQLAlchemyError: em outras falhas de inserção ou de commit.

    Example:
        >>> salvar_deteccao(db, 1, -23.52223000, -46.67362000, 0.84,
        ...                 "capturas/drone_frame_1794000000000.jpg")
        12
    """
    nova = Deteccao(
        id_voo=id_voo,
        latitude=lat,
        longitude=lon,
        confianca_ia=confianca,
        caminho_imagem=img_path,
    )
    db.add(nova)
    db.commit()
    db.refresh(nova)
    return nova.id_deteccao


# ---------------------------------------------------------------------------
# 3. Verificação assíncrona de recorrência espacial
# ---------------------------------------------------------------------------

def verificar_recorrencia_assincrona(
    db: Session,
    nova_deteccao_id: int,
    lat: float,
    lon: float,
    raio_metros: float = 15.0,
) -> None:
    """Registra as recorrências de uma detecção nova por proximidade.

    Consulta, com ``ST_DWithin`` sobre o tipo ``geography`` do PostGIS (distância
    geodésica em metros), todas as outras detecções a até ``raio_metros`` da
    coordenada informada, inclusive as do mesmo voo, e cria um registro em
    ``recorrencia`` para cada uma. É executada como tarefa em segundo plano do
    FastAPI (``BackgroundTasks``), depois da resposta ao operador.

    Args:
        db (sqlalchemy.orm.Session): sessão ativa do banco.
        nova_deteccao_id (int): ``id_deteccao`` da detecção recém-gravada; é
            excluída da busca.
        lat (float): latitude da detecção, em graus decimais.
        lon (float): longitude da detecção, em graus decimais.
        raio_metros (float, optional): raio de tolerância, em metros.
            Padrão: 15.0 (justificado na seção 3.6 do TCC).

    Returns:
        None: os registros são gravados no banco.

    Raises:
        sqlalchemy.exc.ProgrammingError: se a extensão PostGIS não estiver
            habilitada no banco.
        sqlalchemy.exc.SQLAlchemyError: em outras falhas de consulta ou de commit.

    Note:
        A associação depende do erro da odometria: com 15 m, dois registros do
        mesmo resíduo são associados com probabilidade de pelo menos 95 %
        enquanto o erro de posição por eixo for de até cerca de 4 m (seção 4.7
        do TCC).

    Example:
        >>> background_tasks.add_task(
        ...     verificar_recorrencia_assincrona, db, id_deteccao, lat, lon)
    """
    query = text(
        """
        SELECT id_deteccao
        FROM   deteccao
        WHERE  id_deteccao != :nova_id
          AND  ST_DWithin(
                   ST_MakePoint(longitude, latitude)::geography,
                   ST_MakePoint(:lon, :lat)::geography,
                   :raio
               )
        """
    )

    resultado = db.execute(
        query,
        {"nova_id": nova_deteccao_id, "lon": lon, "lat": lat, "raio": raio_metros},
    )

    for row in resultado:
        recorrencia = Recorrencia(
            id_deteccao_hoje=nova_deteccao_id,
            id_deteccao_passado=row.id_deteccao,
        )
        db.add(recorrencia)

    db.commit()
