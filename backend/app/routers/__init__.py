"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

受理/交付路由先注册，使其 ``/exports/{ticket}`` 等两段路径优先于
资源路由的 ``/{module}/{entry_id:int}`` 详情匹配；后者只接受数字 id。
"""
from app.routers import exports, resource

ROUTERS = [exports, resource]
