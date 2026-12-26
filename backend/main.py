from fastapi import FastAPI,WebSocket,WebSocketDisconnect
from model import tokenization,classification
from agent import agent_response
app=FastAPI()
agent_responses={}
@app.get("/")
def home():
	return {"message":"this is home page"}
@app.websocket("/stt")
def stt(websocket: WebSocket):
	pass
@app.get("/decoder_classifier")
def decoder(text: str):
	enc=tokenization(text)
	cl=classification(enc)
	print(cl)
	return {"class":cl}
@app.get("/tts")
def tts(text: str):
	pass
	return Response(content=audio, media_type="audio/wav")

@app.post("/agent_response")
def res(text: str,call_id: int):
	if call_id in agent_responses.keys():
		text+=agent_responses[call_id]
		agent_responses[call_id]=text
	else:
		agent_responses[call_id]=text
	res=agent_response(text)
	text+=res
	agent_responses[call_id]=text
	return {"response":res}
@app.get("/endcall")
def end_call(call_id):
	agent_responses[call_id]=""
	return {"status":"ok"}
