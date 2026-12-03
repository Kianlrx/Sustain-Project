export default function ({ parentElement, data, setTriggerValue }) {
    const form = parentElement.querySelector("form");
    const prompt = form.elements.craving;
    const rows = [...form.querySelectorAll(".slot")];
    prompt.maxLength = data.maxLength;
    let split = form.dataset.split ? JSON.parse(form.dataset.split) : { ...data.split };
    if (!form.dataset.split) {
        prompt.value = data.craving;
        form.elements.meal.value = data.slot;
    }

    function render() {
        form.dataset.split = JSON.stringify(split);
        for (const row of rows) {
            const share = split[row.dataset.slot];
            row.querySelector(".share").textContent = share + "%";
            row.querySelector(".budget").textContent =
                Math.round(data.calories * share / 100).toLocaleString("en-US") + " kcal";
        }
        const total = Object.values(split).reduce((sum, share) => sum + share, 0);
        const warning = form.querySelector(".total");
        warning.hidden = total === 100;
        warning.textContent = `Your meals add up to ${total}% of your daily calories. Aim for 100%.`;
    }
    render();
    for (const row of rows) {
        for (const button of row.querySelectorAll("button")) {
            button.onclick = () => {
                const slot = row.dataset.slot;
                split[slot] = Math.min(100, Math.max(0, split[slot] + Number(button.dataset.change)));
                render();
            };
        }
    }

        // Voice input: the browser turns speech into text (Chrome and Edge support this)
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    const voice = form.querySelector(".voice");
    const status = form.querySelector(".voice-status");
    voice.hidden = !Recognition;
    voice.onclick = () => {
        const recognition = new Recognition();
        recognition.lang = navigator.language || "en-US";
        voice.disabled = true;
        voice.classList.add("listening");
        status.hidden = false;
        status.textContent = "Listening...";
        recognition.onresult = (event) => {
            prompt.value = event.results[0][0].transcript.trim().slice(0, data.maxLength);
            status.textContent = "Check the text, then press Find recipes.";
        };
        recognition.onerror = (event) => {
            status.textContent = event.error === "not-allowed"
                ? "Allow microphone access to use voice input."
                : "Voice input could not be completed. Please try again.";
        };
        recognition.onend = () => {
            voice.disabled = false;
            voice.classList.remove("listening");
            if (status.textContent === "Listening...") status.hidden = true;  // nothing was heard
        };
        recognition.start();
    };

    form.onsubmit = (event) => {
        event.preventDefault();
        setTriggerValue("search", { craving: prompt.value, slot: form.elements.meal.value, split });
    };
}
