"""Verify the installed SDK against a loopback signing fixture. Never reads operator credentials."""
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
import sys
from threading import Thread
from urllib.parse import urlsplit


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        url=urlsplit(self.path)
        fields='authorization;x-api-key;x-timestamp'
        values=''.join(k+':'+self.headers[k]+'\n' for k in fields.split(';'))
        canonical='|'.join(('GET',url.path,url.query,values,fields,''))
        payload='HMAC-SHA256|'+hashlib.sha1(canonical.encode()).hexdigest()
        signature=hmac.new(b'test-secret',payload.encode(),hashlib.sha256).hexdigest()
        actual=self.headers.get('x-api-signature','')
        expected='HMAC-SHA256 SignedHeaders='+fields+', Signature='+signature
        ok=(url.path=='/v1/quote/option-volume-stats/daily' and self.headers['authorization']=='test-token'
            and self.headers['x-api-key']=='test-key' and hmac.compare_digest(actual,expected))
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'code':0,'message':'ok','data':{'verified':ok}}).encode())


def verify():
    # Keep the server independent of the synchronous Python SDK's interpreter lock.
    with ThreadingHTTPServer(('127.0.0.1',0),Endpoint) as httpd:
        worker=Thread(target=httpd.serve_forever,daemon=True)
        worker.start()
        try:
            env={k:v for k,v in os.environ.items() if not k.upper().startswith(('LONGBRIDGE_','LONGPORT_'))
                 and not k.upper().endswith('_PROXY')}
            env['NO_PROXY']='127.0.0.1'
            run=subprocess.run([sys.executable,'-m','scripts.verify_longbridge_api','--fixture',str(httpd.server_port)],
                         capture_output=True,env=env,timeout=15)
            assert run.returncode==0 and json.loads(run.stdout)=={'verified':True},'HMAC verification failed'
            return dict(sdk_hmac_verified=True,transport='loopback',production_requests=0,account_queries=0)
        finally:
            httpd.shutdown()
            worker.join(2)


if __name__=='__main__':
    if sys.argv[1:2]==['--fixture']:
        from longbridge.openapi import HttpClient
        client=HttpClient.from_apikey('test-key','test-secret','test-token',http_url='http://127.0.0.1:'+str(int(sys.argv[2])))
        print(json.dumps(client.request('GET','/v1/quote/option-volume-stats/daily?symbol=NVDA.US&timestamp=1797054456&line_num=22')))
    else:print(json.dumps(verify()))
