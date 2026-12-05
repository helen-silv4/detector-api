"""Modelos ORM das tabelas voo, deteccao e recorrencia.

As tabelas são criadas por ``Base.metadata.create_all`` na inicialização da
API (main.py). O script SQL equivalente está no Apêndice B do TCC.
"""

import datetime

from sqlalchemy import Column, Date, ForeignKey, Integer, Numeric, String

from database import Base


class Voo(Base):
    """Missão de voo (tabela ``voo``).

    Attributes:
        id_voo (int): chave primária, gerada automaticamente.
        data_voo (datetime.date): data da missão; padrão: data do dia.
    """
    __tablename__ = "voo"

    id_voo = Column(Integer, primary_key=True, autoincrement=True)
    data_voo = Column(Date, nullable=False, default=datetime.date.today)


class Deteccao(Base):
    """Ocorrência de resíduo registrada pelo operador (tabela ``deteccao``).

    Attributes:
        id_deteccao (int): chave primária, gerada automaticamente.
        id_voo (int): voo da ocorrência; chave estrangeira para ``voo.id_voo``
            com ``ON DELETE RESTRICT`` (um voo com detecções não pode ser apagado).
        latitude (decimal.Decimal): latitude estimada por odometria, em graus
            decimais, ``NUMERIC(10, 8)``.
        longitude (decimal.Decimal): longitude estimada, em graus decimais,
            ``NUMERIC(11, 8)``.
        confianca_ia (decimal.Decimal | None): maior confiança da última
            inferência, de 0,00 a 1,00, ``NUMERIC(3, 2)``.
        caminho_imagem (str): caminho relativo da imagem de evidência, por exemplo
            ``capturas/drone_frame_<milissegundos>.jpg``.

    Note:
        As oito casas decimais são formato de armazenamento e não indicam a
        exatidão da posição, que depende da odometria.
    """
    __tablename__ = "deteccao"

    id_deteccao = Column(Integer, primary_key=True, autoincrement=True)
    id_voo = Column(
        Integer,
        ForeignKey("voo.id_voo", ondelete="RESTRICT"),
        nullable=False,
    )
    latitude = Column(Numeric(precision=10, scale=8), nullable=False)
    longitude = Column(Numeric(precision=11, scale=8), nullable=False)
    confianca_ia = Column(Numeric(precision=3, scale=2))
    caminho_imagem = Column(String(255), nullable=False)


class Recorrencia(Base):
    """Associação entre uma detecção nova e uma detecção anterior próxima.

    Tabela ``recorrencia``. Os registros são criados por
    :func:`crud.verificar_recorrencia_assincrona` quando a distância entre as duas
    coordenadas é de até 15 m. A tabela referencia ``deteccao`` duas vezes,
    formando um relacionamento de muitos para muitos da tabela com ela mesma.

    Attributes:
        id_recorrencia (int): chave primária, gerada automaticamente.
        id_deteccao_hoje (int): detecção nova; chave estrangeira para ``deteccao``.
        id_deteccao_passado (int): detecção anterior próxima; chave estrangeira
            para ``deteccao``.
    """
    __tablename__ = "recorrencia"

    id_recorrencia = Column(Integer, primary_key=True, autoincrement=True)
    id_deteccao_hoje = Column(
        Integer,
        ForeignKey("deteccao.id_deteccao"),
        nullable=False,
    )
    id_deteccao_passado = Column(
        Integer,
        ForeignKey("deteccao.id_deteccao"),
        nullable=False,
    )
