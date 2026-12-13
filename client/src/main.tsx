import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import { PerimeterProvider } from "@/state/PerimeterContext";
import { ToastProvider } from "@/components/ui";
import "./styles/base.css";
import "./styles/components.css";

// staleTime : a query answered a few seconds ago is not fetched again each time a component mounts (a write
// invalidates what it changes : lib/queries.ts)
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 15_000 } } });

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ToastProvider>
          <PerimeterProvider>
            <App />
          </PerimeterProvider>
        </ToastProvider>
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>,
);
