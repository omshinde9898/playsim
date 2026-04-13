import WorkflowRunner from "./components/WorkflowRunner";

export default function App() {
  return (
    <div className="min-h-screen flex flex-col items-center justify-center p-8">
      <h1 className="text-4xl font-bold mb-2 text-white">PlaySim</h1>
      <p className="text-slate-400 mb-8">Run browser automation workflows with AI</p>
      <WorkflowRunner />
    </div>
  );
}
