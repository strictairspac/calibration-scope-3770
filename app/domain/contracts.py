PROFILE = {"title": "衡湾检测站·量具证书覆盖检索", "direction": "多路候选与资质暂停联动",
    "summary": "衡湾的区域量具服务台受理跨城市计量复校，依据量程端点、证书有效日期和预计交期选实验室。证书范围与临时停单统一进入询价候选生成。",
    "object": "量具复校申请、实验室量程服务线及资质证书范围",
    "outcome": "带有效证书、统一量纲覆盖余量和交期核验的送校实验室清单",
    "workflow": ["受理待校设备的项目和铭牌量程。", "按规范量纲换算端点。", "从设备目录、方法和历史实验室召回。",
                 "过滤证书覆盖空档和资质暂停。", "签发临时资质暂停。", "为采购输出剩余候选和交期。"]}
RECORDS = [
    {"id": "MB-East", "catalog": ["dg20", "differential"], "method": "pressure", "lab": "east", "ticket": "MC-1608",
     "bands": [[0, 8], [8, 25]], "unit": "kpa", "uncertainty": 25, "until": "2027-09-30", "lead_days": 2, "paused": False},
    {"id": "MB-North", "catalog": ["manometer"], "method": "pressure", "lab": "north", "ticket": "MC-1480",
     "bands": [[0, 40000]], "unit": "pa", "uncertainty": 35, "until": "2027-10-18", "lead_days": 4, "paused": False},
    {"id": "MB-Gap", "catalog": ["dg20"], "method": "pressure", "lab": "west", "ticket": "MC-1703",
     "bands": [[0, 10], [12, 35]], "unit": "kpa", "uncertainty": 15, "until": "2027-12-31", "lead_days": 1, "paused": False},
    {"id": "MB-Weigh", "catalog": ["spring"], "method": "force", "lab": "east", "ticket": "MC-1380",
     "bands": [[0, 10]], "unit": "kn", "uncertainty": 10, "until": "2027-08-01", "lead_days": 1, "paused": False},
]
POLICY = {"revision": 1, "max_days": 20, "limit": 12, "weights": {"model": 3, "method": 1, "prior_lab": 2}}
OTHER_POLICY = {**POLICY, "revision": 2, "weights": {"model": 2, "method": 1, "prior_lab": 3}}
QUERY = {"model": "DG20", "method": "pressure", "low": 0, "high": 20, "unit": "kPa", "due": "2027-03-01", "max_uncertainty": 40}
DEMOS = [(QUERY, "MB-East"), ({**QUERY, "low": 11000, "high": 35000, "unit": "pa"}, "MB-North"),
         ({**QUERY, "high": 60}, None), ({**QUERY, "due": "2028-01-01"}, None)]
COMMANDS = {"pause_certificate": "暂停证书服务线。", "resume_certificate": "复核同号证书后恢复候选。",
            "amend_scope": "以当前修订为条件登记新版量程和测量不确定度。"}
