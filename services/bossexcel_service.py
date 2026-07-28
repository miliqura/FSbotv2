import logging
import requests
import os
import time
import uuid
from datetime import date,datetime
from config import BOSS_NAME,BOSS_PWR

logger = logging.getLogger("bossexcel")

class BossexcelDownload:
    def __init__(self):
        pass
        

    def get_token(self):
        url="https://boss-api.shadow-rpa.net/boss/api/v3/manager/login/ldap"

        header={
            "Content-Type":"application/json"
        }

        body={
            "username":BOSS_NAME,
            "password":BOSS_PWR
        }

        response=requests.post(url=url,headers=header,json=body)
        return response.json()["data"]["accessToken"]
    
    def get_usingdata_excel(self,enterpriseinfo:dict,start_date,end_date):
        today = date.today()
        enterpriseName=list(enterpriseinfo.keys())[0]
        organizationUuid=enterpriseinfo[enterpriseName]
        filepath=os.path.join(os.getcwd(), f"{enterpriseName}使用数据_{today}_{uuid.uuid4().hex[:8]}.xlsx")

        url="https://boss-api.shadow-rpa.net/boss/api/v3/aftersales/dashboard/exportTenantDashboard"
        header={
            "authorization":f"Bearer {self.get_token()}",            
            "Content-Type": "application/json"

        }
        body={"organizationUuid":organizationUuid,"startDate":start_date,"endDate":end_date,"sheetNameList":["企业日数据","企业周数据","企业月数据","企业汇总数据","应用日数据","应用周数据","应用月数据","应用汇总数据","应用TOP数据","用户日数据","用户周数据","用户月数据","用户汇总数据","用户TOP数据","数据大盘","应用TOP增加数据","应用TOP减少数据"]}
        response=requests.post(url=url,headers=header,json=body)
        code=response.json()["code"]
        if code==200:
            url="https://boss-api.shadow-rpa.net/boss/api/v3/manager/export/task/page"
            body={
                    "pageNum": 1,
                    "pageSize": 1
                }
            while True:
                time.sleep(5)
                response=requests.post(url=url,headers=header,json=body)
                response=response.json()

                createTime=response["data"][0]["createTime"]
                start_time = datetime.strptime(createTime, "%Y-%m-%d %H:%M:%S")
                current_time = datetime.now()
                time_diff = current_time - start_time
                minutes_diff = time_diff.total_seconds() / 60
                if minutes_diff < 30:
                    status=response["data"][0]["status"]
                    if status=="success":
                        tuuid=response["data"][0]["uuid"]
                        url="https://boss-api.shadow-rpa.net/boss/api/v3/manager/export/task/download/with/audit"
                        body={
                            "uuid": tuuid
                        }
                        response=requests.post(url=url,headers=header,json=body).json()
                        datafileUrl=response["data"]

                        with requests.get(datafileUrl,stream=True) as r:
                            r.raise_for_status()
                            with open(filepath,'wb') as f:
                                for chunk in r.iter_content(chunk_size=8192):
                                    if chunk:
                                        f.write(chunk)
                                logger.info("文件已经保存至：%s", filepath)
                                return filepath
                else:
                    return None