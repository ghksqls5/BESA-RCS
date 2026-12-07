"""POI 램프(경광등+부저) 설정

램프 N번 = 램프 서버(server/)의 보드 besa-lampN (예전 이름 vesa-lampN).
로봇이 poi_id 위치에 도착하면 그 램프를 켜고, 그 위치를 떠나면 끈다.
"""
from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey
from sqlalchemy.sql import func

from app.database import Base


class LampConfig(Base):
    __tablename__ = "lamp_configs"

    lamp_no = Column(Integer, primary_key=True, autoincrement=False)           # 1..LAMP_COUNT
    board_name = Column(String(50), nullable=False)                             # 램프 서버 보드 이름 (besa-lampN)
    ip_address = Column(String(50), nullable=True)                              # 보드 IP (비어 있으면 발견 시 자동 기입)
    mac_address = Column(String(17), nullable=True)                             # 보드 MAC (AA:BB:CC:DD:EE:FF) — IP가 바뀌어도 어떤 보드인지 식별용
    channel = Column(Integer, nullable=False, default=0)                        # 릴레이 채널 (0 = 1·2번 동시, 1/2 = 해당 채널만)
    poi_id = Column(Integer, ForeignKey("map_pois.id", ondelete="SET NULL"), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
