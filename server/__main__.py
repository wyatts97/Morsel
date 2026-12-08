import uvicorn

from . import config

if __name__ == "__main__":
    uvicorn.run("server.app:app", host=config.HOST, port=config.PORT, proxy_headers=True)
